"""Source-derived HTC eye-control report codec; no device I/O.

The CRC and packing match static observations of libEChipConnection.dll from
the supplied 1.3.1.1 MSI. This does not establish cold-start or tracker readiness.
Serial bytes are explicit: the caller must validate their encoding against its
device's HID serial. No alternative CRC profiles are silently attempted.
"""
from dataclasses import dataclass, field
import zlib

REPORT_LENGTH = 64
STATUS_PREFIX = b"\x03\xd0\x2c"

@dataclass(frozen=True)
class EyeControlStatus:
    # Original query path reads byte61; challenge path reads bytes62..63.
    status: int
    nonce: bytes = field(repr=False)

def _native(backend):
    from .wire_backend import wire_backend
    return wire_backend(backend)=='rust'

def parse_status(report: bytes,*,backend=None) -> EyeControlStatus:
    if not isinstance(report, bytes):
        raise TypeError("HID report must be immutable bytes")
    if _native(backend):
        from .rust_hid import transform
        _,raw=transform(1,report)
        return EyeControlStatus(raw[0],raw[1:3])
    if len(report) != REPORT_LENGTH:
        raise ValueError("Expected exactly 64 bytes including report ID")
    if report[:3] != STATUS_PREFIX:
        raise ValueError("Not an HTC eye-control status report")
    return EyeControlStatus(report[61], report[62:64])

def challenge_crc(serial: bytes, nonce: bytes,*,backend=None) -> int:
    """IEEE CRC-32(serial || nonce), with standard complement-in/out.

    The shipped DLL's first inline pass starts at 0xffffffff and complements
    its output. Its second pass complements the incoming CRC, processes the
    two nonce bytes, and complements the result. zlib exposes that same
    incremental public accumulator convention.
    """
    if not isinstance(serial, bytes) or not isinstance(nonce, bytes):
        raise TypeError("Serial and nonce must be explicit immutable bytes")
    if not serial or len(serial) > 1024 or b"\0" in serial:
        raise ValueError("Expected a nonempty serial without a C-string terminator")
    if len(nonce) != 2:
        raise ValueError("Expected the two-byte nonce from a full status report")
    if _native(backend):
        from .rust_hid import transform
        return transform(2,nonce+serial)[0]
    return zlib.crc32(nonce, zlib.crc32(serial)) & 0xffffffff

def build_keepalive(serial: bytes, status_report: bytes,*,backend=None) -> bytes:
    """Build a feature report only; caller owns any future transmission.

    Success means only that a reference-format report was constructed.
    It is not evidence that the headset accepted it or enabled its cameras.
    """
    if _native(backend):
        if not isinstance(serial,bytes) or not isinstance(status_report,bytes):raise TypeError('Serial and report must be immutable bytes')
        if len(status_report)!=64:raise ValueError('Expected exactly 64 status report bytes')
        from .rust_hid import transform
        return transform(3,status_report+serial)[1]
    status = parse_status(status_report,backend='python')
    crc = challenge_crc(serial, status.nonce,backend='python')
    report = bytearray(REPORT_LENGTH)
    report[:4] = b"\x04\x78\x29\x38"
    report[0x0a] = 8
    report[0x2f:0x32] = bytes((((crc >> 25) | 0x80) & 255,
                              (crc >> 17) & 255, (crc >> 9) & 255))
    return bytes(report)

def build_status_request(*,backend=None) -> bytes:
    """Build the initial 0x2978 request observed in the original DLL.

    VA0x1800086df..8744 sets report4, command0x2978, payload length0x38,
    payload byte0=1 and byte8=1. Other payload bytes are initialized to zero
    here rather than reproducing unspecified source stack contents. That
    reserved-byte choice and the request's cold-start effect need hardware
    verification. It is not a firmware-update packet or a readiness claim.
    """
    if _native(backend):
        from .rust_hid import transform
        return transform(4)[1]
    report=bytearray(REPORT_LENGTH)
    report[:4]=b"\x04\x78\x29\x38"
    report[4]=1
    report[12]=1
    return bytes(report)

def build_tracking_status(value: int,*,backend=None) -> bytes:
    """Build the source SetEyeStatus feature report without transmitting it.

    The original converts its uint8 input to zero/nonzero before encoding it.
    The meaning and device-side effect of this report remain unverified.
    """
    if type(value) is not int or not 0<=value<=255:
        raise ValueError('Expected an unsigned byte status')
    if _native(backend):
        from .rust_hid import transform
        return transform(5,option=value)[1]
    report=bytearray(REPORT_LENGTH)
    report[:4]=b'\x04\x78\x29\x38'
    report[10]=4
    report[46]=0x11 if value else 0x10
    return bytes(report)
