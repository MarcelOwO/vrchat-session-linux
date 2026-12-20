"""Experimental Linux HTC HID control transport, separate from image capture.

Default CLI mode observes status only. --respond sends the source-derived
keepalive in response to fresh valid status reports. --request-status sends the
single initial request recovered from the original DLL. Its cold-start effect
is unverified. No firmware update, USB reset or driver detach is implemented.
"""
import argparse
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import platform
import re
import select
import stat
import struct
import sys
import time

from .eye_hid import build_keepalive, build_status_request, parse_status

def hid_ioctl(direction, number, size):
    """Linux generic ioctl encoding, checked against linux/hidraw.h on x86-64."""
    return (direction << 30) | (size << 16) | (ord("H") << 8) | number

HID_MAX_DESCRIPTOR_SIZE = 4096
HIDIOCGRDESCSIZE = hid_ioctl(2, 1, 4)
HIDIOCGRDESC = hid_ioctl(2, 2, 4 + HID_MAX_DESCRIPTOR_SIZE)
HIDIOCGRAWINFO = hid_ioctl(2, 3, 8)
HIDIOCSFEATURE64 = hid_ioctl(3, 6, 64)
HIDIOCGFEATURE64 = hid_ioctl(3, 7, 64)
HIDIOCGRAWUNIQ256 = hid_ioctl(2, 8, 256)

class HidDisconnected(OSError):
    """The selected HID disappeared before open or during a read."""

def control_nodes(root=Path("/sys/class/hidraw")):
    """Discover only the HTC control interface; device identity is rechecked on open."""
    from .eye_discovery_backend import eye_discovery_backend
    if eye_discovery_backend() == 'rust':
        from .rust_eye_discovery import control_nodes as discover_nodes
        return discover_nodes(root)
    from .eye_discovery import _htc_hid_identity, _inventory_entries, _HOTPLUG_ERRORS
    found=[]
    for node in _inventory_entries(root):
        if not node.name.startswith('hidraw'):
            continue
        try:
            if _htc_hid_identity(node/'device'):
                found.append('/dev/' + node.name)
        except OSError as error:
            if error.errno not in _HOTPLUG_ERRORS:
                raise
    return found

def select_node(node):
    if node!="auto":return node
    from .eye_discovery import DiscoveryError, select_status_hid
    try:
        return select_status_hid(allow_fd_fallback=True).node
    except DiscoveryError as error:
        raise ValueError(str(error)) from error

def _read_identity(fd, command, buffer):
    try:
        return fcntl.ioctl(fd,command,buffer,True)
    except OSError as error:
        if error.errno in (errno.ENODEV,errno.ENXIO,errno.ESHUTDOWN):
            raise HidDisconnected(error.errno,'HID device disconnected during identity read') from error
        raise

class LinuxHid:
    def __new__(cls,*args,io_backend=None,**kwargs):
        if cls is LinuxHid:
            from .hid_backend import hid_backend
            if hid_backend(io_backend)=='rust':
                from .rust_hid_io import RustLinuxHid
                return object.__new__(RustLinuxHid)
        return object.__new__(cls)
    def __init__(self, node, *, writable=False,io_backend=None):
        self.io_backend='python'
        node = str(node)
        if not re.fullmatch(r"/dev/hidraw[0-9]+", node):
            raise ValueError("Select an explicit /dev/hidrawN node")
        if sys.platform != "linux" or platform.machine().lower() not in ("x86_64", "amd64"):
            raise RuntimeError("This transport currently supports Linux x86-64 only")
        self.fd = None
        self.writable = writable
        flags = (os.O_RDWR if writable else os.O_RDONLY) | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW
        try:fd = os.open(node, flags)
        except OSError as error:
            if error.errno in (errno.ENOENT,errno.ENODEV,errno.ENXIO,errno.ESHUTDOWN):
                raise HidDisconnected(error.errno,'HID device is no longer present') from error
            raise
        try:
            if not stat.S_ISCHR(os.fstat(fd).st_mode):
                raise ValueError("Selected path is not a character device")
            info = bytearray(8)
            _read_identity(fd,HIDIOCGRAWINFO,info)
            bus, vendor, product = struct.unpack("=IHH", info)
            if (bus, vendor, product) != (3, 0x0bb4, 0x0309):
                raise ValueError("Selected node is not the USB HTC 0bb4:0309 control interface")
            self.fd = fd
        except BaseException:
            os.close(fd)
            raise

    def require_usb_port(self, expected, *, sysfs=Path('/sys')):
        from .eye_discovery import vive_pro_usb_port
        if self.fd is None:
            raise RuntimeError('HID transport is closed')
        dev = os.fstat(self.fd).st_rdev
        device = Path(sysfs)/'dev/char'/f'{os.major(dev)}:{os.minor(dev)}'/'device'
        try:
            actual = vive_pro_usb_port(device.resolve(strict=True))
        except FileNotFoundError as error:
            raise HidDisconnected(errno.ENODEV, 'HTC control device disappeared during port check') from error
        if actual != expected:
            raise ValueError('Opened HID does not match the VIVE Pro product and discovered USB port')

    def _report_descriptor(self):
        """Read the kernel-cached HID descriptor for the opened device."""
        if self.fd is None:
            raise RuntimeError("HID transport is closed")
        size_buffer = bytearray(4)
        _read_identity(self.fd,HIDIOCGRDESCSIZE,size_buffer)
        size, = struct.unpack("=I",size_buffer)
        if not 0 < size <= HID_MAX_DESCRIPTOR_SIZE:
            raise ValueError("Invalid HTC HID descriptor size")
        report = bytearray(4 + HID_MAX_DESCRIPTOR_SIZE)
        struct.pack_into("=I",report,0,size)
        _read_identity(self.fd,HIDIOCGRDESC,report)
        return bytes(report[4:4+size])

    def require_status_usage(self):
        from .hid_descriptor import top_level_usages
        if (0xff00,1) not in top_level_usages(self._report_descriptor()):
            raise ValueError("Opened HID no longer matches the HTC status collection")

    def require_tracking_status_report(self):
        from .hid_descriptor import has_tracking_status_report
        if not has_tracking_status_report(self._report_descriptor()):
            raise ValueError("Opened HTC HID lacks the 64-byte tracking status feature report")

    def read(self, deadline):
        if self.fd is None:
            raise RuntimeError("HID transport is closed")
        while True:
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                return None
            try:
                ready, _, _ = select.select([self.fd], [], [], remaining)
                if not ready:
                    return None
                data = os.read(self.fd, 4096)
                if not data:
                    raise HidDisconnected(errno.ENODEV, "HID stream closed")
                return data
            except OSError as error:
                if error.errno in (errno.EINTR, errno.EAGAIN):
                    continue
                if isinstance(error,HidDisconnected):raise
                if error.errno in (errno.ENODEV,errno.ENXIO,errno.ESHUTDOWN):
                    raise HidDisconnected(error.errno,'HID device disconnected during read') from error
                raise

    def read_eye_info(self):
        if self.fd is None:
            raise RuntimeError("HID transport is closed")
        report = bytearray(64)
        report[:3] = bytes.fromhex("04 87 29")
        if _read_identity(self.fd, HIDIOCGFEATURE64, report) != len(report):
            raise OSError(errno.EIO, "Incomplete HTC information feature report")
        return bytes(report)

    def send_feature(self, report):
        if self.fd is None:
            raise RuntimeError("HID transport is closed")
        if not self.writable:
            raise PermissionError("Observation mode cannot send feature reports")
        if not isinstance(report, bytes) or len(report) != 64 or report[:4] != b"\x04\x78\x29\x38":
            raise ValueError("Only a 64-byte reference HTC eye-control feature report is supported")
        result = fcntl.ioctl(self.fd, HIDIOCSFEATURE64, bytearray(report), True)
        if result != 64:
            raise OSError(errno.EIO, "Feature ioctl did not return the complete report length")

    def serial_bytes(self):
        """Read this verified HID's ASCII serial without logging or normalizing it.

        Linux returns the HID unique string. Restricting automatic mode to ASCII
        avoids guessing UTF-16/UTF-8 conversion. Capture parity remains unverified.
        """
        if self.fd is None:raise RuntimeError("HID transport is closed")
        buffer=bytearray(256)
        length=_read_identity(self.fd,HIDIOCGRAWUNIQ256,buffer)
        if not 1<length<=len(buffer):raise ValueError("HID serial is absent or truncated")
        value=bytes(buffer[:length])
        if value[-1:]!=b"\0" or b"\0" in value[:-1]:raise ValueError("HID serial is not a complete terminated string")
        serial=value[:-1]
        if not all(0x21<=byte<=0x7e for byte in serial):
            raise ValueError("Automatic HID serial mode supports printable ASCII without whitespace only")
        return serial

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

def observe(transport, *, seconds=2.0, max_reports=128, serial=None, request_status=False):
    """Observe, optionally respond, and return counters without report payloads.

    Reads have a monotonic deadline. The Linux feature ioctl itself is governed
    by the kernel HID driver's timeout, not this Python deadline.
    """
    if not math.isfinite(seconds) or not 0 < seconds <= 30:
        raise ValueError("seconds must be finite and in (0, 30]")
    if type(max_reports) is not int or not 1 <= max_reports <= 4096:
        raise ValueError("max_reports must be an integer in [1, 4096]")
    if type(request_status) is not bool:raise ValueError("request_status must be a boolean")
    if serial is not None:
        # Validate before touching the transport; do not log these bytes.
        build_keepalive(serial, b"\x03\xd0\x2c" + bytes(61))
    result = {"mode": "respond" if serial is not None else "request_status" if request_status else "observe",
              "reports": 0, "valid_status_reports": 0, "ignored_reports": 0,
              "feature_reports_sent": 0, "feature_send_errors": 0,
              "status_requests_sent":0,"keepalive_responses_sent":0,"status_codes":{},
              "tracking_verified": False, "stop_reason": "deadline_or_no_input"}
    deadline = time.monotonic()+seconds
    if request_status:
        try:transport.send_feature(build_status_request())
        except OSError as error:
            result.update(feature_send_errors=1,send_errno=error.errno,stop_reason="status_request_failed")
            return result
        result["status_requests_sent"]=1
        result["feature_reports_sent"]=1
    next_send = 0.0
    while result["reports"] < max_reports and time.monotonic() < deadline:
        try:
            report = transport.read(deadline)
        except OSError as error:
            result.update(stop_reason="read_failed", read_errno=error.errno)
            break
        if report is None:
            break
        result["reports"] += 1
        try:
            status=parse_status(report)
        except (TypeError, ValueError):
            result["ignored_reports"] += 1
            continue
        result["valid_status_reports"] += 1
        key=str(status.status)
        result["status_codes"][key]=result["status_codes"].get(key,0)+1
        now = time.monotonic()
        if serial is not None and now >= next_send and now < deadline:
            try:
                transport.send_feature(build_keepalive(serial, report))
            except OSError as error:
                result["feature_send_errors"] += 1
                result["send_errno"] = error.errno
                result["stop_reason"] = "feature_send_failed"
                break
            result["feature_reports_sent"] += 1
            result["keepalive_responses_sent"] += 1
            next_send = time.monotonic()+0.5
    else:
        if result["reports"] >= max_reports:
            result["stop_reason"] = "report_limit"
    return result

def eye_usb_present(root=Path("/sys/bus/usb/devices")):
    for device in root.glob("*"):
        try:
            if ((device/"idVendor").read_text().strip().lower(),
                (device/"idProduct").read_text().strip().lower()) == ("2104", "020f"):
                return True
        except OSError:
            continue
    return False

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", default="auto", help="HTC /dev/hidrawN; default auto requires exactly one matching device")
    parser.add_argument("--seconds", type=float, default=2.0)
    parser.add_argument("--max-reports", type=int, default=128)
    parser.add_argument("--output", type=Path, required=True, help="new JSON result, never overwritten")
    parser.add_argument("--respond", action="store_true", help="send reference keepalive responses; default observes only")
    parser.add_argument("--request-status", action="store_true", help="send one original-format initial status request; cold-start effect unverified")
    parser.add_argument("--serial-file", type=Path, help="exact HID serial bytes, with at most one optional LF/CRLF terminator")
    parser.add_argument("--device-serial",action="store_true",help="read the verified HID's ASCII serial for responses; never logged")
    args = parser.parse_args(argv)
    if bool(args.respond)!=(bool(args.serial_file) or args.device_serial) or (args.serial_file and args.device_serial):
        parser.error("--respond requires exactly one of --serial-file or --device-serial")
    if not math.isfinite(args.seconds) or not 0 < args.seconds <= 30 or not 1 <= args.max_reports <= 4096:
        parser.error("seconds must be in (0,30]; max-reports in [1,4096]")
    serial = None
    if args.serial_file:
        with args.serial_file.open("rb") as stream:
            serial = stream.read(1027)
        if serial.endswith(b"\r\n"):
            serial = serial[:-2]
        elif serial.endswith(b"\n"):
            serial = serial[:-1]
        build_keepalive(serial, b"\x03\xd0\x2c"+bytes(61))
    fd = os.open(args.output, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w") as output:
        before = eye_usb_present()
        result = {"mode": "respond" if args.respond else "request_status" if args.request_status else "observe", "tracking_verified": False}
        try:
            candidate = None
            if args.node == 'auto':
                from .eye_discovery import select_status_hid
                candidate = select_status_hid(allow_fd_fallback=True)
            with LinuxHid(candidate.node if candidate else args.node,
                          writable=args.respond or args.request_status) as transport:
                if candidate is not None:
                    transport.require_usb_port(candidate.usb_topology)
                    transport.require_status_usage()
                if args.device_serial:serial=transport.serial_bytes()
                result = observe(transport, seconds=args.seconds, max_reports=args.max_reports, serial=serial,request_status=args.request_status)
        except (OSError, ValueError, RuntimeError) as error:
            result.update(stop_reason="transport_error", error_type=type(error).__name__)
            if isinstance(error, OSError):
                result["errno"] = error.errno
        result["eye_usb_present_before"] = before
        result["eye_usb_present_after"] = eye_usb_present()
        json.dump(result, output, indent=2)
        output.write("\n")
    print(f"Saved control diagnostic to {args.output}; live tracking is not verified")
    return 1 if result.get("stop_reason") in ("transport_error", "feature_send_failed", "read_failed", "status_request_failed") else 0

if __name__ == "__main__":
    raise SystemExit(main())
