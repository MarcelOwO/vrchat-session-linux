"""Direct and time-bounded access to the Eye v2 SDK for fixation trials."""
from contextlib import contextmanager, suppress
import ctypes as C
import math
import multiprocessing
from pathlib import Path
import signal
import time
from types import SimpleNamespace

from .frames import EyeDataV2, _check_host


@contextmanager
def sdk_reader(library_path):
    """Poll the public x64 Eye v2 ABI for a reference fixation run."""
    _check_host()
    if C.sizeof(EyeDataV2) != 240:
        raise RuntimeError('Unexpected EyeData_v2 ABI size')
    library = C.CDLL(str(Path(library_path).resolve(strict=True)))
    for name, parameters in (('Initial', [C.c_int32, C.c_void_p]),
                             ('Release', [C.c_int32]),
                             ('GetEyeData_v2', [C.POINTER(EyeDataV2)])):
        function = getattr(library, name)
        function.argtypes = parameters
        function.restype = C.c_int32
    result = library.Initial(2, None)
    if result:
        raise RuntimeError(f'Eye v2 initialization returned {result}')

    def read():
        data = EyeDataV2()
        result = library.GetEyeData_v2(C.byref(data))
        if result == 13:  # DATA_NOT_FOUND
            return None
        if result:
            raise RuntimeError(f'GetEyeData_v2 returned {result}')
        return SimpleNamespace(data=data, identity=(data.frame_sequence, data.timestamp),
                               published_monotonic_ns=time.monotonic_ns())

    try:
        yield read
    finally:
        result = library.Release(2)
        if result:
            raise RuntimeError(f'Eye v2 release returned {result}')


def _serve_reads(library_path, peer):
    # The presenter owns Ctrl+C and disposes of this worker after hiding the overlay.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    with peer:
        try:
            with sdk_reader(library_path) as read:
                peer.send(('ready', None))
                while True:
                    command = peer.recv()
                    if command == 'release':
                        break
                    if command != 'read':
                        raise ValueError(f'Unexpected fixation command {command!r}')
                    sample = read()
                    frame = None if sample is None else (sample.published_monotonic_ns, bytes(sample.data))
                    peer.send(('frame', frame))
            peer.send(('released', None))
        except (BrokenPipeError, EOFError):
            return
        except Exception as error:
            with suppress(OSError):
                peer.send(('error', str(error)[:1024]))


@contextmanager
def bounded_sdk_reader(library_path, *, timeout=10.):
    """Keep control of the overlay if a native SDK call hangs or crashes."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('The SDK call timeout must be positive and finite')
    context = multiprocessing.get_context('spawn')
    parent, child = context.Pipe()
    worker = context.Process(target=_serve_reads, args=(library_path, child), daemon=True)
    idle = False
    released = False

    def exchange(operation, expected, command=None):
        nonlocal idle
        idle = False
        try:
            if command is not None:
                parent.send(command)
            if not parent.poll(timeout):
                raise TimeoutError(f'Eye v2 SDK {operation} exceeded {timeout:g} seconds')
            tag, payload = parent.recv()
        except (EOFError, BrokenPipeError, ConnectionResetError) as error:
            raise RuntimeError(f'Eye v2 SDK worker exited during {operation}') from error
        if tag == 'error':
            raise RuntimeError(payload)
        if tag != expected:
            raise RuntimeError(f'Unexpected SDK worker reply during {operation}: {tag!r}')
        idle = True
        return payload

    def read():
        frame = exchange('GetEyeData_v2', 'frame', 'read')
        if frame is None:
            return None
        stamp, raw = frame
        data = EyeDataV2.from_buffer_copy(raw)
        return SimpleNamespace(data=data, identity=(data.frame_sequence, data.timestamp),
                               published_monotonic_ns=stamp)

    with parent, child:
        worker.start()
        try:
            child.close()
            exchange('Initial', 'ready')
            try:
                yield read
            finally:
                if idle:
                    exchange('Release', 'released', 'release')
                    released = True
        finally:
            parent.close()
            if released:
                worker.join(timeout)
            if worker.is_alive():
                worker.kill()
            worker.join()
            worker.close()
