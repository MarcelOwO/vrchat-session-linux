"""Bounded pipes to an explicitly started, owned OpenXR overlay helper.

Importing this module performs no runtime, window or device operations. The
helper is a separate process so a stalled graphics/runtime call can be stopped
without cancelling a thread in the tracking or VR application.
"""
import math
import os
from pathlib import Path
import selectors
import shutil
import struct
import subprocess
import sys
import threading
import time

from .calibration_visuals import CalibrationPresentationError


MAX_PAYLOAD = 4 * 1024 * 1024
_REQUEST = struct.Struct('<III')
_RESPONSE = struct.Struct('<iI')
_SUCCESS_LENGTHS = {1: 4, 2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 7: 0, 8: 4, 9: 0, 10: 48}


class OpenXROverlayError(CalibrationPresentationError):
    """A helper error, with its numeric status when a valid peer reply exists."""

    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


def _helper_command(command):
    if command is None:
        configured = os.environ.get('SRANIPAL_LINUX_OPENXR_HELPER')
        if configured is not None:
            command = [configured]
        else:
            name = 'sranipal-linux-openxr-overlay'
            installed = shutil.which(name)
            # Absolute console-script launches need not include their bin directory in PATH.
            sibling = Path(sys.executable).parent / name
            local = Path(__file__).resolve().parents[2] / 'build/native' / name
            if installed:
                command = [installed]
            elif sibling.is_file() and os.access(sibling, os.X_OK):
                command = [sibling]
            elif local.is_file() and os.access(local, os.X_OK):
                command = [local]
            else:
                raise OpenXROverlayError('OpenXR overlay helper is unavailable; build or install '
                                         'sranipal-linux-openxr-overlay, or set SRANIPAL_LINUX_OPENXR_HELPER')
    if isinstance(command, (str, bytes, os.PathLike)):
        raise ValueError('Helper command must be a sequence of executable and arguments')
    try:
        result = [os.fspath(part) for part in command]
    except (TypeError, ValueError) as error:
        raise ValueError('Invalid overlay helper command') from error
    if not result or any(not isinstance(part, str) or not part or '\0' in part for part in result):
        raise ValueError('Overlay helper arguments must be nonempty strings without NUL')
    return result


class OpenXROverlayTransport:
    """One serialized request/reply stream to one owned helper process.

    A timeout or malformed frame closes the channel: the outcome of its last
    command is unknown, so a late reply must not be mistaken for a later one.
    A well-formed nonzero peer status preserves the channel for cleanup or the
    explicitly unavailable-IPD fallback. All calls, including large uploads,
    use one monotonic deadline for their write and reply.
    """

    def __init__(self, command=None, timeout=10.):
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Overlay helper timeout must be positive and finite')
        self.timeout = float(timeout)
        self.process = None
        self._lock = threading.Lock()
        self._closed = False
        self._ready = False
        command = _helper_command(command)
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=None, bufsize=0, start_new_session=True)
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
            hello = self._receive(time.monotonic() + self.timeout, expected_length=5)
            if hello != b'SRXR1':
                raise OpenXROverlayError('Invalid OpenXR overlay helper handshake')
            self._ready = True
        except BaseException as error:
            self._closed = True
            self._shutdown_process()
            if isinstance(error, OSError):
                raise OpenXROverlayError(f'Could not start OpenXR overlay helper: {error}') from error
            raise

    @staticmethod
    def _wait(fd, events, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OpenXROverlayError('OpenXR overlay helper timed out')
        with selectors.DefaultSelector() as selector:
            selector.register(fd, events)
            if not selector.select(remaining):
                raise OpenXROverlayError('OpenXR overlay helper timed out')

    def _write(self, data, deadline):
        view = memoryview(data)
        fd = self.process.stdin.fileno()
        while view:
            self._wait(fd, selectors.EVENT_WRITE, deadline)
            try:
                count = os.write(fd, view)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError as error:
                raise OpenXROverlayError(f'OpenXR overlay helper write failed: {error}') from error
            if count <= 0:
                raise OpenXROverlayError('OpenXR overlay helper closed its input')
            view = view[count:]

    def _read(self, count, deadline):
        result = bytearray()
        fd = self.process.stdout.fileno()
        while len(result) < count:
            self._wait(fd, selectors.EVENT_READ, deadline)
            try:
                block = os.read(fd, min(count - len(result), 65536))
            except (BlockingIOError, InterruptedError):
                continue
            except OSError as error:
                raise OpenXROverlayError(f'OpenXR overlay helper read failed: {error}') from error
            if not block:
                raise OpenXROverlayError('OpenXR overlay helper exited before completing its reply')
            result.extend(block)
        return bytes(result)

    def _receive(self, deadline, *, expected_length):
        status, size = _RESPONSE.unpack(self._read(_RESPONSE.size, deadline))
        if size > MAX_PAYLOAD:
            raise OpenXROverlayError('OpenXR overlay helper reply exceeds the size limit')
        if status == 0 and size != expected_length:
            raise OpenXROverlayError('Invalid OpenXR overlay helper reply length')
        body = self._read(size, deadline)
        if status:
            try:
                message = body.decode('utf-8', errors='strict')
            except UnicodeDecodeError as error:
                raise OpenXROverlayError('Invalid OpenXR overlay helper error encoding') from error
            raise OpenXROverlayError(message or f'OpenXR overlay helper error {status}', status=status)
        return body

    def _exchange(self, opcode, handle, payload, deadline):
        self._write(_REQUEST.pack(opcode, handle, len(payload)), deadline)
        if payload:
            self._write(payload, deadline)
        return self._receive(deadline, expected_length=_SUCCESS_LENGTHS[opcode])

    def check_alive(self):
        """Check only the owned process; send no helper or runtime command."""
        if self._closed:
            raise OpenXROverlayError('OpenXR overlay helper is closed')
        code = self.process.poll()
        if code is not None:
            raise OpenXROverlayError(f'OpenXR overlay helper exited with status {code}')

    def request(self, opcode, handle=0, payload=b''):
        if type(opcode) is not int or opcode not in _SUCCESS_LENGTHS:
            raise ValueError('Unknown overlay helper opcode')
        if type(handle) is not int or not 0 <= handle <= 0xffffffff:
            raise ValueError('Overlay handle must be an unsigned 32-bit integer')
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise TypeError('Overlay helper payload must be bytes')
        size = payload.nbytes if isinstance(payload, memoryview) else len(payload)
        if size > MAX_PAYLOAD:
            raise ValueError('Overlay helper request exceeds the size limit')
        payload = bytes(payload)
        deadline = time.monotonic() + self.timeout
        if not self._lock.acquire(timeout=self.timeout):
            raise OpenXROverlayError('OpenXR overlay helper is busy')
        try:
            if self._closed:
                raise OpenXROverlayError('OpenXR overlay helper is closed')
            try:
                result = self._exchange(opcode, handle, payload, deadline)
            except BaseException as error:
                if not isinstance(error, OpenXROverlayError) or error.status is None:
                    self._closed = True
                    self._shutdown_process()
                raise
            if opcode == 9:
                self._closed = True
                self._shutdown_process()
            return result
        finally:
            self._lock.release()

    def _shutdown_process(self):
        process = self.process
        if process is None:
            return
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()
        try:
            process.wait(timeout=min(self.timeout, .25))
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=.5)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            process.kill()
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=.5)
        except subprocess.TimeoutExpired as error:
            raise OpenXROverlayError('Owned OpenXR overlay helper did not exit after termination') from error

    def close(self):
        # A request owns its lock for at most its I/O deadline plus bounded
        # process cleanup. Do not wait forever for callers using other threads.
        if not self._lock.acquire(timeout=self.timeout + 1.5):
            raise OpenXROverlayError('OpenXR overlay helper is busy during shutdown')
        try:
            try:
                if not self._closed and self._ready:
                    self._exchange(9, 0, b'', time.monotonic() + self.timeout)
            finally:
                self._closed = True
                self._shutdown_process()
        finally:
            self._lock.release()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is None:
            self.close()
        else:
            try:
                self.close()
            except OpenXROverlayError:
                pass  # Preserve the original operation failure.
