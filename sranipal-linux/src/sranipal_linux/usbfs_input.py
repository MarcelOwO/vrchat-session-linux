"""Linux usbfs bulk-IN queue. Requests and their storage belong to one open fd."""
from collections import deque
import ctypes as C
import errno
import os
import select


def usbfs_ioctl(direction, number, size):
    return direction << 30 | size << 16 | ord('U') << 8 | number


class BulkUrb(C.Structure):
    _fields_ = [('type', C.c_ubyte), ('endpoint', C.c_ubyte), ('status', C.c_int),
                ('flags', C.c_uint), ('buffer', C.c_void_p), ('buffer_length', C.c_int),
                ('actual_length', C.c_int), ('start_frame', C.c_int), ('stream_id', C.c_uint),
                ('error_count', C.c_int), ('signr', C.c_uint), ('usercontext', C.c_void_p)]


SUBMITURB = usbfs_ioctl(2, 10, C.sizeof(BulkUrb))
DISCARDURB = usbfs_ioctl(0, 11, 0)
REAPURBNDELAY = usbfs_ioctl(1, 13, C.sizeof(C.c_void_p))
READ_BYTES = 16384
READ_DEPTH = 4


_ioctl = C.CDLL(None, use_errno=True).ioctl
_ioctl.argtypes = [C.c_int, C.c_ulong]
_ioctl.restype = C.c_int


def _urb_ioctl(fd, command, address):
    # usbfs retains the original userspace address until reap. Python's
    # fcntl.ioctl can stage small buffers in temporary storage or truncate an
    # integer argument to C int. Use a pointer-width argument to libc instead.
    if _ioctl(fd, command, C.c_void_p(address)) < 0:
        code = C.get_errno()
        raise OSError(code, os.strerror(code))


class QueuedBulkInput:
    """Single-owner endpoint reader. The transport closes the fd on terminal errors."""
    def __init__(self, fd, endpoint):
        self.fd = fd
        self.slots = {}
        self.order = deque()
        self.completed = set()
        self.tail = b''
        self.transfers_received = 0
        self.bytes_received = 0
        self.poll_timeouts = 0
        self.poller = select.poll()
        self.poller.register(fd, select.POLLOUT)
        for _ in range(READ_DEPTH):
            buffer = C.create_string_buffer(READ_BYTES)
            urb = BulkUrb(type=3, endpoint=endpoint, buffer=C.addressof(buffer), buffer_length=READ_BYTES)
            self.slots[C.addressof(urb)] = urb, buffer

    def status(self):
        return {'depth': READ_DEPTH, 'transfer_bytes': READ_BYTES,
                'transfers_received': self.transfers_received, 'bytes_received': self.bytes_received,
                'poll_timeouts': self.poll_timeouts}

    def _submit(self, address):
        urb, _ = self.slots[address]
        urb.status = urb.actual_length = 0
        _urb_ioctl(self.fd, SUBMITURB, address)
        self.order.append(address)

    def start(self):
        for address in self.slots:
            self._submit(address)

    def _reap(self):
        pointer = C.c_void_p()
        _urb_ioctl(self.fd, REAPURBNDELAY, C.addressof(pointer))
        address = pointer.value
        if address not in self.slots or address in self.completed or address not in self.order:
            raise OSError(errno.EIO, 'Unexpected usbfs input completion')
        self.completed.add(address)
        return address

    def read(self, max_bytes, timeout_ms):
        # timeout_ms applies the caller's original absolute deadline on each wait.
        if self.tail:
            data, self.tail = self.tail[:max_bytes], self.tail[max_bytes:]
            return data
        while self.order[0] not in self.completed:
            try:
                events = self.poller.poll(timeout_ms())
            except InterruptedError:
                continue
            if not events:
                self.poll_timeouts += 1
                return None
            flags = events[0][1]
            if flags & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                raise OSError(errno.ENODEV, 'Eye USB input queue disconnected')
            if flags & select.POLLOUT:
                try:
                    self._reap()
                except OSError as error:
                    if error.errno in (errno.EINTR, errno.EAGAIN):
                        continue
                    raise
        address = self.order.popleft()
        self.completed.remove(address)
        urb, buffer = self.slots[address]
        if urb.status:
            code = -urb.status if urb.status < 0 else errno.EIO
            raise OSError(code, 'Eye USB bulk input completion failed')
        if not 0 <= urb.actual_length <= READ_BYTES:
            raise OSError(errno.EIO, 'Invalid eye USB bulk input completion length')
        data = buffer[:urb.actual_length]
        self._submit(address)
        self.transfers_received += 1
        self.bytes_received += len(data)
        self.tail = data[max_bytes:]
        return data[:max_bytes]

    def stop(self):
        """Cancel and reap before reusing this open file for another channel."""
        for address in self.order:
            if address not in self.completed:
                try:
                    _urb_ioctl(self.fd, DISCARDURB, address)
                except OSError as error:
                    # A completed request is no longer pending and can be reaped.
                    if error.errno != errno.EINVAL:
                        raise
        while len(self.completed) < len(self.order):
            try:
                self._reap()
            except InterruptedError:
                continue
        self.tail = b''
        self.order.clear()
        self.completed.clear()
