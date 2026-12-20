"""Experimental Linux usbfs bulk transport for an explicitly selected eye device.

Uses Linux usbdevice_fs.h directly, with no vendor executable dependencies.
Opening claims interface 0; it never detaches a driver or resets a device.
Control requests are issued only by explicit method calls. Hardware remains
unverified, including effects of the device-info request payload.
"""
from contextlib import contextmanager
import ctypes as C
import errno
import fcntl
import math
import os
import platform
import re
import stat
import struct
import sys
import time
from .usbfs_input import QueuedBulkInput, READ_BYTES, usbfs_ioctl
from .usb_records import control_setup,info_request,validate_descriptor,connection_topology
from .usb_startup import UsbStartup

class BulkTransfer(C.Structure):
    _fields_=[('ep',C.c_uint),('length',C.c_uint),('timeout',C.c_uint),('data',C.c_void_p)]

class ControlTransfer(C.Structure):
    _fields_=[('request_type',C.c_uint8),('request',C.c_uint8),('value',C.c_uint16),
              ('index',C.c_uint16),('length',C.c_uint16),('timeout',C.c_uint32),('data',C.c_void_p)]

USBDEVFS_BULK=usbfs_ioctl(3,2,C.sizeof(BulkTransfer))
USBDEVFS_CONTROL=usbfs_ioctl(3,0,C.sizeof(ControlTransfer))
USBDEVFS_CLAIMINTERFACE=usbfs_ioctl(2,15,4)
USBDEVFS_RELEASEINTERFACE=usbfs_ioctl(2,16,4)
_CONNECTION_INFO = struct.Struct('=IIIIB7s')
USBDEVFS_CONNINFO_EX = usbfs_ioctl(2, 32, _CONNECTION_INFO.size)


def _opened_port(fd,*,backend=None):
    data = bytearray(_CONNECTION_INFO.size)
    fcntl.ioctl(fd, USBDEVFS_CONNINFO_EX, data, True)
    return connection_topology(bytes(data),backend=backend)


class PartialWriteError(OSError):
    """A request may have partially reached the device; do not resend blindly."""

class UsbDeadlineExpired(TimeoutError):
    """The deadline expired before a USB transfer was submitted."""

class LegacyClockNotSubmitted(UsbDeadlineExpired):
    """No part of the legacy two-transfer exchange was submitted."""

class EyeUsbDisconnected(OSError):
    """Discovery, interface acquisition or input reported a missing USB device."""

class EyeUsbNodeMissing(EyeUsbDisconnected):
    """The device node was absent when open was attempted."""

class EyeUsbNodePermissionDenied(PermissionError):
    """The enumerated node is not yet accessible to this process."""

@contextmanager
def _detect_disconnect(operation):
    try:
        yield
    except OSError as error:
        if error.errno in (errno.ENODEV,errno.ENXIO,errno.ESHUTDOWN):
            raise EyeUsbDisconnected(error.errno,f'Eye USB device disappeared during {operation}') from error
        raise

class LinuxEyeUsb:
    READ_ENDPOINT=0x83
    WRITE_ENDPOINT=0x05

    def __new__(cls,*args,io_backend=None,**kwargs):
        if cls is LinuxEyeUsb:
            from .usb_backend import usb_backend
            if usb_backend(io_backend)=='rust':
                from .rust_usb_io import RustLinuxEyeUsb
                return object.__new__(RustLinuxEyeUsb)
        return object.__new__(cls)

    def __init__(self,node,*,clock=time.monotonic,expected_topology=None,response_profile='revision',backend=None,io_backend=None):
        self.io_backend='python'
        if response_profile not in ('revision','platform-service'):
            raise ValueError('Unknown eye device-information response profile')
        self.response_profile = response_profile
        self._input = None
        if sys.platform!='linux' or platform.machine().lower() not in ('x86_64','amd64'):
            raise RuntimeError('usbfs transport currently supports Linux x86-64 only')
        if not re.fullmatch(r'/dev/bus/usb/[0-9]{3}/[0-9]{3}',str(node)):
            raise ValueError('Select an explicit /dev/bus/usb/BBB/DDD node')
        from .wire_backend import wire_backend
        self.wire_backend=wire_backend(backend)
        self.fd=None;self.clock=clock;self._claimed=False;self._startup=None
        try:
            fd=os.open(node,os.O_RDWR|os.O_CLOEXEC|os.O_NOFOLLOW)
        except PermissionError as error:
            raise EyeUsbNodePermissionDenied(error.errno, 'Read/write access required for eye USB node', str(node)) from error
        except FileNotFoundError as error:
            raise EyeUsbNodeMissing(error.errno, 'Eye USB node missing during open', str(node)) from error
        except OSError as error:
            if error.errno in (errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN):
                raise EyeUsbDisconnected(error.errno, 'Eye USB device disappeared during open', str(node)) from error
            raise
        try:
            with _detect_disconnect('interface acquisition'):
                info=os.fstat(fd)
                if not stat.S_ISCHR(info.st_mode) or os.major(info.st_rdev)!=189:
                    raise ValueError('Selected path is not a Linux USB device node')
                descriptor=os.read(fd,18)
                validate_descriptor(descriptor,backend=self.wire_backend)
                if expected_topology is not None and _opened_port(fd,backend=self.wire_backend) != expected_topology:
                    raise ValueError('Opened eye USB port differs from the discovered port')
                self._startup=UsbStartup(backend=self.wire_backend)
                fcntl.ioctl(fd,USBDEVFS_CLAIMINTERFACE,struct.pack('=I',0))
            self._claimed=True;self.fd=fd
        except BaseException:
            try:os.close(fd)
            finally:
                if self._startup is not None:self._startup.close()
            raise

    def _timeout(self,deadline):
        if isinstance(deadline,bool) or not math.isfinite(deadline):raise ValueError('Expected a finite monotonic deadline')
        remaining=deadline-self.clock()
        if remaining<=0:raise UsbDeadlineExpired('USB deadline already expired')
        return min(60000,max(1,math.ceil(remaining*1000)))

    def _bulk(self,endpoint,buffer,length,deadline):
        if self.fd is None:raise RuntimeError('USB transport is closed')
        transfer=BulkTransfer(endpoint,length,self._timeout(deadline),C.addressof(buffer))
        return fcntl.ioctl(self.fd,USBDEVFS_BULK,bytearray(bytes(transfer)),True)

    @property
    def input_queue_status(self):
        return self._input.status() if self._input is not None else None

    def read(self,deadline,*,max_bytes=None):
        if max_bytes is None:
            # The platform service submits 0x4000-byte reads on endpoint 0x83.
            max_bytes = READ_BYTES if self.response_profile == 'platform-service' else 65536
        if type(max_bytes) is not int or not 1<=max_bytes<=1024*1024:raise ValueError('Invalid bulk read bound')
        if self._input is not None:
            try:
                self._timeout(deadline)
                with _detect_disconnect('queued bulk read'):
                    return self._input.read(max_bytes, lambda: self._timeout(deadline))
            except UsbDeadlineExpired:
                return None
            except BaseException:
                self.close()
                raise
        buffer=C.create_string_buffer(max_bytes)
        while True:
            try:
                with _detect_disconnect('bulk read'):
                    count=self._bulk(self.READ_ENDPOINT,buffer,max_bytes,deadline)
                break
            except UsbDeadlineExpired:
                return None
            except OSError as error:
                if error.errno == errno.EINTR:
                    continue
                if error.errno in (errno.EAGAIN, errno.ETIMEDOUT):
                    return None
                raise
        if type(count) is not int or not 0<=count<=max_bytes:raise OSError('Invalid bulk read byte count')
        return bytes(buffer.raw[:count])

    def read_device_info(self,deadline):
        """Read reference vendor/interface request 48 and validate its profile.

        Requires an already opened device. This does not send the separate
        undocumented initialization request used by the reference.
        """
        from .eye_device_info import parse_device_info
        if self.fd is None:raise RuntimeError('USB transport is closed')
        buffer=C.create_string_buffer(512)
        transfer=ControlTransfer(*control_setup(2,backend=self.wire_backend),self._timeout(deadline),C.addressof(buffer))
        with _detect_disconnect('device information read'):
            count=fcntl.ioctl(self.fd,USBDEVFS_CONTROL,bytearray(bytes(transfer)),True)
        if type(count) is not int or not 0<=count<=512:raise OSError('Invalid control transfer byte count')
        return parse_device_info(bytes(buffer.raw[:count]), response_profile=self.response_profile,backend=self.wire_backend)

    def query_device_info(self,deadline):
        """Explicitly send the service's 24-byte query, then read device info.

        A submitted OUT with an unknown result ends the attempt. Device removal
        while reading the reply to a completed OUT can be handled by the normal
        identity-bound supervisor on a newly acquired device.
        """
        if self.fd is None:raise RuntimeError('USB transport is closed')
        self._startup.query_check()
        payload=info_request(backend=self.wire_backend)
        buffer=C.create_string_buffer(payload,len(payload))
        transfer=ControlTransfer(*control_setup(1,backend=self.wire_backend),self._timeout(deadline),C.addressof(buffer))
        self._startup.begin_query()
        try:
            count=fcntl.ioctl(self.fd,USBDEVFS_CONTROL,bytearray(bytes(transfer)),True)
        except OSError as error:
            raise OSError(error.errno, 'Eye device information request failed during OUT; delivery unknown') from error
        if count!=len(payload):raise PartialWriteError(errno.EIO,'Incomplete device information query; device outcome unknown')
        info=self.read_device_info(deadline)
        self._startup.complete_query()
        return info

    def read_tracker_clock_ctrl1(self,deadline):
        """Read the reference service's ctrl1 tracker timestamp.

        The service selects this request only after probing device capability;
        callers must make that selection explicitly. Units and actual device
        behavior remain unverified. This method does not run during startup.
        """
        from .time_sync import tracker_clock_setup,parse_ctrl1_clock_response
        if self.fd is None:raise RuntimeError('USB transport is closed')
        buffer=C.create_string_buffer(8)
        transfer=ControlTransfer(*tracker_clock_setup('ctrl1',backend=self.wire_backend),self._timeout(deadline),C.addressof(buffer))
        with _detect_disconnect('ctrl1 clock read'):
            count=fcntl.ioctl(self.fd,USBDEVFS_CONTROL,bytearray(bytes(transfer)),True)
        if count!=8:raise OSError('Incomplete tracker clock response')
        return parse_ctrl1_clock_response(buffer.raw,backend=self.wire_backend)

    def probe_clock_method(self,deadline):
        """Probe the source ctrl1 IN request once, before channel startup.

        A known unsupported-control response selects legacy; other failures
        remain errors instead of turning a disconnect into a legacy OUT. A
        failed/ambiguous probe cannot be retried on the same transport.
        """
        if self.fd is None:raise RuntimeError('USB transport is closed')
        self._startup.begin_probe()
        try:self.read_tracker_clock_ctrl1(deadline)
        except OSError as error:
            if error.errno not in (errno.EPIPE,errno.EOPNOTSUPP,errno.ENOSYS):raise
            self._startup.complete_probe('legacy');return 'legacy'
        self._startup.complete_probe('ctrl1');return 'ctrl1'

    def read_tracker_clock_legacy(self,deadline):
        """Explicitly perform the service's legacy clock query, including OUT.

        Call only after the caller has selected a legacy-capable profile. A
        failed or short OUT has an unknown outcome and is never retried here.
        This request has not been verified on physical hardware.
        """
        from .time_sync import legacy_clock_request,parse_legacy_clock_response,tracker_clock_setup
        if self.fd is None:raise RuntimeError('USB transport is closed')
        payload=legacy_clock_request(backend=self.wire_backend)
        buffer=C.create_string_buffer(payload,len(payload))
        try:
            timeout = self._timeout(deadline)
        except UsbDeadlineExpired as error:
            raise LegacyClockNotSubmitted('Legacy clock deadline expired before sending the request') from error
        out=ControlTransfer(*tracker_clock_setup('legacy-out',backend=self.wire_backend),timeout,C.addressof(buffer))
        count=fcntl.ioctl(self.fd,USBDEVFS_CONTROL,bytearray(bytes(out)),True)
        if count!=len(payload):raise PartialWriteError(errno.EIO,'Incomplete legacy clock request; device outcome unknown')
        buffer=C.create_string_buffer(len(payload))
        try:
            timeout = self._timeout(deadline)
        except UsbDeadlineExpired as error:
            raise TimeoutError(errno.ETIMEDOUT,'Legacy clock request sent; deadline expired before reading its reply') from error
        incoming=ControlTransfer(*tracker_clock_setup('legacy-in',backend=self.wire_backend),timeout,C.addressof(buffer))
        with _detect_disconnect('legacy clock reply read'):
            count=fcntl.ioctl(self.fd,USBDEVFS_CONTROL,bytearray(bytes(incoming)),True)
        if count!=len(payload):raise OSError('Incomplete legacy clock response')
        return parse_legacy_clock_response(buffer.raw,backend=self.wire_backend)

    def _channel_command(self,channel,deadline,*,opening):
        if self.fd is None:raise RuntimeError('USB transport is closed')
        if type(channel) is not int or not 0<=channel<12:raise ValueError('Expected channel index 0..11')
        self._startup.check_channel(channel,opening)
        self._timeout(deadline)
        self._startup.begin_channel(channel,opening)
        try:
            if opening and self.response_profile == 'platform-service' and self._input is None:
                self._input = QueuedBulkInput(self.fd, self.READ_ENDPOINT)
                with _detect_disconnect('priming bulk input'):
                    self._input.start()
            transfer=ControlTransfer(*control_setup(3 if opening else 4,channel,backend=self.wire_backend),self._timeout(deadline),None)
            count=fcntl.ioctl(self.fd,USBDEVFS_CONTROL,bytearray(bytes(transfer)),True)
            if count!=0:raise OSError('Unexpected channel control transfer length')
        except BaseException:
            if self._input is not None:
                self.close()
            raise
        self._startup.complete_channel(channel,opening)
        if not opening and self._input is not None and not self._startup.has_open:
            try:
                self._input.stop()
            except BaseException:
                self.close()
                raise
            self._input = None

    def open_channel(self,channel,deadline):
        """Explicitly send the service's source-derived channel-open request."""
        self._channel_command(channel,deadline,opening=True)

    def next_unused_channel(self):
        """Select the first locally unused slot without sending a USB command.

        The caller owns this transport on one thread. This cannot discover
        device state left by an earlier process; an uncertain slot on this
        handle is never treated as unused.
        """
        if self.fd is None:raise RuntimeError('USB transport is closed')
        return self._startup.next_unused()

    def close_channel(self,channel,deadline):
        """Explicitly send the matching channel-close request; never retry."""
        self._channel_command(channel,deadline,opening=False)

    def write(self,data,deadline):
        if not isinstance(data,bytes) or not 1<=len(data)<=1024*1024:raise ValueError('Supply bounded nonempty bulk bytes')
        buffer=C.create_string_buffer(data)
        count=self._bulk(self.WRITE_ENDPOINT,buffer,len(data),deadline)
        if count!=len(data):raise PartialWriteError(errno.EIO,f'USB wrote {count} of {len(data)} bytes; device outcome unknown')
        return count

    def close(self):
        if self.fd is None:return
        fd=self.fd;self.fd=None
        try:
            if self._claimed:
                try:fcntl.ioctl(fd,USBDEVFS_RELEASEINTERFACE,struct.pack('=I',0))
                except OSError:pass  # Device may already have disappeared.
        finally:
            self._claimed=False
            try:
                os.close(fd)
            finally:
                # Close retires pending usbfs transfers even after failed
                # submission, reap, or interface release. Keep buffers alive until then.
                self._input = None
                if self._startup is not None:self._startup.close()

    def __enter__(self):return self
    def __exit__(self,*_):self.close()
