"""Bounded same-user facial capture events, separate from continuous SDK files.

Linux policy: each subscriber retains at most two pending events, dropping the
oldest if it cannot keep up. There is no latest-value replay on connection.
Generation changes discard pending events, but cannot retract an in-flight
socket write. Retiring a lost capture closes the existing subscriber streams
so their SDK hosts can expire the last pose while the listener awaits reconnect.
Model inference, lifecycle decisions and device I/O belong to the caller.
"""
from collections import deque
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import socket
import stat
import struct
import threading
import time

from .eye_parameter_server import EyeParameterServer
from .frames import frame_directory
from .lip_tracker import GRAPH_SHA256, PARAMS_SHA256
from .live_readout import DEFAULT_MAX_AGE_NS, publication_is_fresh

IMAGE_BYTES = 320000
RAW_COUNT = 30
MODEL_ID = hashlib.sha256(bytes.fromhex(GRAPH_SHA256 + PARAMS_SHA256)).digest()
_HELLO = struct.Struct('<8s32sII')
_HANDSHAKE = _HELLO.pack(b'SRLPIN01', MODEL_ID, IMAGE_BYTES, RAW_COUNT)
_HEADER = struct.Struct('<16s32sQQiQ')
_RAW = struct.Struct('<30f')
_LENGTH = struct.Struct('<I')
_PAYLOAD_BYTES = _HEADER.size + IMAGE_BYTES + _RAW.size
_IO_TIMEOUT = .5
_RETRY_SECONDS = .25
_MAX_CLIENTS = 4
_UINT64_MAX = (1 << 64) - 1


@dataclass(frozen=True)
class FacialInput:
    producer_id: bytes
    source_id: bytes
    generation: int
    index: int
    timestamp_ms: int
    published_ns: int
    image: bytes
    raw: tuple[float, ...]


def _uint64(value, name):
    if type(value) is not int or not 0 <= value <= _UINT64_MAX:
        raise ValueError(f'Expected unsigned 64-bit {name}')
    return value


def _image_and_raw(image, raw):
    if not isinstance(image, (bytes, bytearray, memoryview)):
        raise TypeError('Expected packed facial image bytes')
    if (image.nbytes if isinstance(image, memoryview) else len(image)) != IMAGE_BYTES:
        raise ValueError('Expected 320000-byte packed facial image')
    image = bytes(image)
    # Packing snapshots caller-owned arrays and performs the float32 conversion
    # once. Decode/validate the converted values, including overflow to infinity.
    try:
        if len(raw) != RAW_COUNT:
            raise ValueError('Expected 30 facial model outputs')
        values = tuple(raw)
        packed = _RAW.pack(*values)
    except (TypeError, struct.error, OverflowError) as error:
        raise ValueError('Expected 30 finite nonnegative float32 outputs') from error
    values = _RAW.unpack(packed)
    if not all(math.isfinite(value) and value >= 0 for value in values):
        raise ValueError('Expected 30 finite nonnegative float32 outputs')
    return image, packed


def _decode_input(payload):
    if len(payload) != _PAYLOAD_BYTES:
        raise ValueError('Unexpected facial input payload length')
    producer, source, generation, index, timestamp, published = _HEADER.unpack_from(payload)
    if index == 0:
        raise ValueError('Facial input index starts at one')
    raw = _RAW.unpack_from(payload, _HEADER.size + IMAGE_BYTES)
    if not all(math.isfinite(value) and value >= 0 for value in raw):
        raise ValueError('Invalid facial model output')
    return FacialInput(producer, source, generation, index, timestamp, published,
                       bytes(payload[_HEADER.size:_HEADER.size + IMAGE_BYTES]), raw)


def _same_user(sock):
    _, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid():
        raise PermissionError('Facial input peer belongs to another user')


def _receive_exact(sock, size, stop, *, deadline=None, allow_idle=False):
    """Each partial read has one deadline; idle connections may wait for a header."""
    result = bytearray()
    if deadline is None and not allow_idle:
        deadline = time.monotonic() + _IO_TIMEOUT
    while len(result) < size:
        if stop.is_set():
            raise ConnectionAbortedError('Facial input transport stopped')
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            raise TimeoutError('Incomplete facial input packet timed out')
        sock.settimeout(min(.1, max(.001, deadline - now)) if deadline is not None else .1)
        try:
            part = sock.recv(size - len(result))
        except socket.timeout:
            continue
        if not part:
            raise EOFError('Facial input peer disconnected')
        if deadline is None:
            deadline = time.monotonic() + _IO_TIMEOUT
        result.extend(part)
    return bytes(result)


def _private_directory(path, *, create):
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError('Facial input directory must be private to the current user')


class _Peer:
    def __init__(self, sock):
        self.socket = sock
        self.pending = deque()
        self.ready = False
        self.retired = False
        self.thread = None


class FacialInputServer(EyeParameterServer):
    """Nonblocking producer enqueue with bounded, isolated subscriber workers.

    The inherited private helpers own the inode-recorded lock, stale socket
    reclamation and owned-inode cleanup; no eye runtime is created or accessed.
    """
    def __init__(self, source_id, directory=None):
        if not isinstance(source_id, str) or not source_id:
            raise ValueError('Expected a nonempty physical facial source identity')
        super().__init__(None, directory=directory)
        self.path = self.directory / 'facial-input.sock'
        self.source_id = hashlib.sha256(source_id.encode('utf-8')).digest()
        self.producer_id = os.urandom(16)
        self._condition = threading.Condition()
        self._peers = set()
        self._generation = 0
        self._paused = False
        self._index = 0
        self._started = False
        self._closed = False
        self._stats = dict(published=0, enqueued=0, sent=0, queue_drops=0,
                           generation_drops=0, stale_generation_inputs=0,
                           rejected_clients=0, transport_errors=0)
        self.last_error = None

    @property
    def generation(self):
        with self._condition:
            return self._generation

    def snapshot(self):
        with self._condition:
            return dict(self._stats, clients=sum(peer.ready for peer in self._peers),
                        peer_count=len(self._peers), running=self._started and not self._closed,
                        generation=self._generation, index=self._index, last_error=self.last_error)

    def start(self):
        with self._condition:
            if self._started or self._closed:
                raise RuntimeError('Facial input server cannot be started twice')
        _private_directory(self.directory, create=True)
        self._acquire_endpoint()
        sock = None
        bound = False
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(self.path))
            bound = True
            info = self.path.lstat()
            self._identity = info.st_dev, info.st_ino
            os.chmod(self.path, 0o600)
            record = self._socket_record(self.path.lstat())
            if os.pwrite(self._owner_fd, record, 0) != len(record):
                raise OSError('Incomplete facial socket ownership record')
            os.ftruncate(self._owner_fd, len(record))
            sock.listen(_MAX_CLIENTS)
            sock.settimeout(.1)
            with self._condition:
                self.socket = sock
                self._started = True
                self.thread = threading.Thread(target=self._serve, args=(sock,),
                                               name='sranipal-facial-input', daemon=True)
                self.thread.start()
        except BaseException:
            if sock is not None:
                sock.close()
            if bound:
                self._unlink_owned()
            self._release_endpoint()
            with self._condition:
                self.socket = None
                self.thread = None
                self._started = False
            raise
        return self

    def next_generation(self):
        with self._condition:
            if self._closed:
                raise RuntimeError('Facial input server is closed')
            self._generation = _uint64(self._generation + 1, 'generation')
            self._paused = False
            for peer in self._peers:
                self._stats['generation_drops'] += len(peer.pending)
                peer.pending.clear()
            return self._generation

    def retire_generation(self):
        """Tell connected hosts to drop the lost capture immediately. Keep the listener for recovery."""
        with self._condition:
            if self._paused:
                return
            self._paused = True
            for peer in self._peers:
                self._stats['generation_drops'] += len(peer.pending)
                peer.pending.clear()
                peer.retired = True
                peer.ready = False
                try:
                    peer.socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # A peer may have already disconnected.
            self._condition.notify_all()

    def publish(self, image, raw, *, timestamp_ms, published_ns, generation):
        if type(timestamp_ms) is not int or not -(1 << 31) <= timestamp_ms < (1 << 31):
            raise ValueError('Expected signed 32-bit facial timestamp')
        _uint64(published_ns, 'publication timestamp')
        _uint64(generation, 'generation')
        image, packed_raw = _image_and_raw(image, raw)
        with self._condition:
            if not self._started or self._closed:
                raise RuntimeError('Facial input server is not running')
            if self._paused or generation != self._generation:
                self._stats['stale_generation_inputs'] += 1
                return False
            self._index = _uint64(self._index + 1, 'index')
            payload = _HEADER.pack(self.producer_id, self.source_id, generation, self._index,
                                   timestamp_ms, published_ns) + image + packed_raw
            packet = _LENGTH.pack(len(payload)) + payload
            self._stats['published'] += 1
            for peer in self._peers:
                if not peer.ready:
                    continue
                if len(peer.pending) == 2:
                    peer.pending.popleft()
                    self._stats['queue_drops'] += 1
                peer.pending.append(packet)
                self._stats['enqueued'] += 1
            self._condition.notify_all()
        return True

    def _serve(self, listener):
        while not self._stop.is_set():
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._condition:
                if self._closed or len(self._peers) >= _MAX_CLIENTS:
                    self._stats['rejected_clients'] += 1
                    client.close()
                    continue
                peer = _Peer(client)
                self._peers.add(peer)
                peer.thread = threading.Thread(target=self._send_peer, args=(peer,),
                                               name='sranipal-facial-subscriber', daemon=True)
                peer.thread.start()

    def _send_peer(self, peer):
        try:
            _same_user(peer.socket)
            hello = _receive_exact(peer.socket, len(_HANDSHAKE), self._stop)
            if hello != _HANDSHAKE:
                raise ValueError('Unexpected facial protocol or model identity')
            peer.socket.settimeout(_IO_TIMEOUT)
            peer.socket.sendall(_HANDSHAKE)
            with self._condition:
                if peer.retired:
                    return
                peer.ready = True
            while not self._stop.is_set():
                with self._condition:
                    self._condition.wait_for(lambda: peer.pending or peer.retired or self._stop.is_set(), timeout=.1)
                    if peer.retired or self._stop.is_set():
                        break
                    packet = peer.pending.popleft() if peer.pending else None
                if packet is None:
                    # Detect a disconnected idle subscriber without consuming
                    # protocol bytes (the client sends no post-handshake data).
                    peer.socket.settimeout(.001)
                    try:
                        extra = peer.socket.recv(1, socket.MSG_PEEK)
                    except socket.timeout:
                        continue
                    if not extra:
                        break
                    raise ValueError('Unexpected client data after facial handshake')
                peer.socket.settimeout(_IO_TIMEOUT)
                peer.socket.sendall(packet)
                with self._condition:
                    self._stats['sent'] += 1
        except (OSError, EOFError, ValueError) as error:
            with self._condition:
                if not peer.retired and not self._stop.is_set():
                    self._stats['transport_errors'] += 1
                    self.last_error = str(error)
        finally:
            peer.socket.close()
            with self._condition:
                self._peers.discard(peer)

    def close(self):
        with self._condition:
            self._closed = True
            self._stop.set()
            listener, self.socket = self.socket, None
            peers = tuple(self._peers)
            self._condition.notify_all()
        if listener is not None:
            listener.close()
        for peer in peers:
            try:
                peer.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        deadline = time.monotonic() + 1.
        for thread in (self.thread, *(peer.thread for peer in peers)):
            if thread is not None and thread is not threading.current_thread():
                thread.join(max(0., deadline - time.monotonic()))
        try:
            if self._owner_fd is not None:
                self._unlink_owned()
        finally:
            self._release_endpoint()


class FacialInputClient:
    """Ordered receiver with bounded framing, same-UID checks and reconnects."""
    def __init__(self, on_input, *, directory=None, on_disconnect=None):
        if not callable(on_input) or (on_disconnect is not None and not callable(on_disconnect)):
            raise TypeError('Expected callable facial input handlers')
        self.on_input = on_input
        self.on_disconnect = on_disconnect
        self.directory = Path(directory) if directory is not None else frame_directory()
        self.path = self.directory / 'facial-input.sock'
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._socket = None
        self._connected = False
        self._closed = False
        self._last = None
        self._connection_identity = None
        self.last_error = None
        self._stats = dict(connections=0, disconnects=0, received=0, delivered=0,
                           dropped_index_gaps=0, rejected=0, stale_inputs=0, callback_errors=0)

    @property
    def connected(self):
        with self._lock:
            return self._connected

    def snapshot(self):
        with self._lock:
            return dict(self._stats, connected=self._connected, last_error=self.last_error,
                        last_published_ns=None if self._last is None else self._last.published_ns)

    def start(self):
        with self._lock:
            if self._thread is not None or self._closed:
                raise RuntimeError('Facial input client cannot be started twice')
            self._thread = threading.Thread(target=self._run, name='sranipal-facial-receiver', daemon=True)
            self._thread.start()
        return self

    def _connect(self):
        _private_directory(self.directory, create=False)
        info = self.path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError('Invalid facial input socket ownership or mode')
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(_IO_TIMEOUT)
            sock.connect(str(self.path))
            _same_user(sock)
            sock.sendall(_HANDSHAKE)
            if _receive_exact(sock, len(_HANDSHAKE), self._stop) != _HANDSHAKE:
                raise ValueError('Unexpected facial protocol or model identity')
            return sock
        except BaseException:
            sock.close()
            raise

    def _deliver(self, event):
        # A monotonic timestamp from this same host is required even if input
        # indices are ordered. Future timestamps are rejected as well as stale.
        if not publication_is_fresh(event.published_ns, time.monotonic_ns(), DEFAULT_MAX_AGE_NS):
            with self._lock:
                self._stats['stale_inputs'] += 1
            raise ValueError('Stale or future facial input timestamp')
        with self._lock:
            identity = event.producer_id, event.source_id
            if self._connection_identity is not None and identity != self._connection_identity:
                raise ValueError('Facial producer identity changed within one connection')
            previous = self._last
            if previous is not None and previous.producer_id == event.producer_id:
                if (previous.source_id != event.source_id or event.generation < previous.generation or
                        event.index <= previous.index or event.published_ns < previous.published_ns):
                    raise ValueError('Duplicate or reordered facial input')
                self._stats['dropped_index_gaps'] += event.index - previous.index - 1
            self._connection_identity = identity
            self._last = event
            self._stats['received'] += 1
        try:
            self.on_input(event)
        except Exception:
            with self._lock:
                self._stats['callback_errors'] += 1
            raise
        with self._lock:
            self._stats['delivered'] += 1

    def _run(self):
        while not self._stop.is_set():
            sock = None
            was_connected = False
            try:
                sock = self._connect()
                with self._lock:
                    if self._stop.is_set():
                        break
                    self._socket = sock
                    self._connected = was_connected = True
                    self._connection_identity = None
                    self._stats['connections'] += 1
                while not self._stop.is_set():
                    length = _LENGTH.unpack(_receive_exact(sock, _LENGTH.size, self._stop, allow_idle=True))[0]
                    if length != _PAYLOAD_BYTES:
                        raise ValueError('Unexpected facial input packet length')
                    event = _decode_input(_receive_exact(sock, length, self._stop))
                    self._deliver(event)
            except Exception as error:
                with self._lock:
                    if not self._stop.is_set():
                        self._stats['rejected'] += 1
                        self.last_error = f'{type(error).__name__}: {error}'
            finally:
                if sock is not None:
                    sock.close()
                with self._lock:
                    self._socket = None
                    self._connected = False
                    if was_connected:
                        self._stats['disconnects'] += 1
                if was_connected and self.on_disconnect is not None:
                    try:
                        self.on_disconnect()
                    except Exception as error:
                        with self._lock:
                            self._stats['callback_errors'] += 1
                            self.last_error = f'{type(error).__name__}: {error}'
            self._stop.wait(_RETRY_SECONDS)

    def close(self):
        with self._lock:
            self._closed = True
            self._stop.set()
            self._connected = False
            sock, thread = self._socket, self._thread
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        # Caller callbacks are arbitrary Python code: close is bounded, but
        # cannot terminate a callback which the caller itself blocks forever.
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.)

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()
