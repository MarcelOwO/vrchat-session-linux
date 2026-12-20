"""Explicit final SDK-frame input for the experimental native bridge.

This module does not turn neural network outputs into tracking values.
Use only final, validated SDK-layout frames. Raw inference is a separate API.
"""
import ctypes as C
import os
import math
import platform
from pathlib import Path
import struct
import tempfile
import time

class Vector3(C.Structure):
    _fields_ = [(name, C.c_float) for name in ("x", "y", "z")]

class Vector2(C.Structure):
    _fields_ = [(name, C.c_float) for name in ("x", "y")]

class SingleEye(C.Structure):
    _fields_ = [("validity", C.c_uint64), ("origin_mm", Vector3),
                ("direction", Vector3), ("pupil_diameter_mm", C.c_float),
                ("openness", C.c_float), ("pupil_position", Vector2)]

class CombinedEye(C.Structure):
    _fields_ = [("eye", SingleEye), ("convergence_valid", C.c_uint8),
                ("convergence_mm", C.c_float)]

class Improvements(C.Structure):
    _fields_ = [("count", C.c_int32), ("items", C.c_int32 * 10)]

class Verbose(C.Structure):
    _fields_ = [("left", SingleEye), ("right", SingleEye),
                ("combined", CombinedEye), ("improvements", Improvements)]

class Expression(C.Structure):
    _fields_ = [(name, C.c_float) for name in ("wide", "squeeze", "frown")]

class EyeData(C.Structure):
    _fields_ = [("no_user", C.c_uint8), ("frame_sequence", C.c_int32),
                ("timestamp", C.c_int32), ("verbose", Verbose)]

class EyeDataV2(C.Structure):
    _fields_ = [("no_user", C.c_uint8), ("frame_sequence", C.c_int32),
                ("timestamp", C.c_int32), ("verbose", Verbose),
                ("left_expression", Expression), ("right_expression", Expression)]

class LipDataV1(C.Structure):
    _fields_ = [("frame", C.c_int32), ("time", C.c_int32),
                ("image", C.c_void_p), ("weights", C.c_float * 27)]

class LipDataV2(C.Structure):
    _fields_ = [("frame", C.c_int32), ("time", C.c_int32),
                ("image", C.c_void_p), ("weights", C.c_float * 60)]

class LipWire(C.Structure):
    _fields_ = [("frame", C.c_int32), ("time", C.c_int32), ("weights", C.c_float * 60)]

class LipWireV1(C.Structure):
    _fields_ = [("frame", C.c_int32), ("time", C.c_int32), ("weights", C.c_float * 27)]

# Optional eye publication sections, in wire order.
EYE_VERBOSE_END = C.sizeof(Verbose)
EYE_LEGACY_VALUES_END = EYE_VERBOSE_END + 6 * C.sizeof(C.c_float)
EYE_IMAGE_END = EYE_LEGACY_VALUES_END + 20000
EYE_PREDICTION_END = EYE_IMAGE_END + 30 * C.sizeof(C.c_float)


def _check_host():
    if (platform.machine().lower() not in {"x86_64", "amd64"}
            or C.sizeof(C.c_void_p) != 8 or struct.pack("=I", 1) != b"\1\0\0\0"):
        raise RuntimeError("Only little-endian x86-64 ABI is supported")

def validate_frame(frame):
    """Validate framing-relevant fields without interpreting SDK validity bits."""
    def finite_fields(value):
        for name, field_type in value._fields_:
            field = getattr(value, name)
            if field_type is C.c_float:
                if not math.isfinite(field):
                    raise ValueError(f"Non-finite SDK field: {name}")
            elif isinstance(field, C.Structure):
                finite_fields(field)
            elif isinstance(field, C.Array) and field_type._type_ is C.c_float:
                if not all(math.isfinite(item) for item in field):
                    raise ValueError(f"Non-finite SDK array: {name}")
    if isinstance(frame, (EyeData, EyeDataV2)):
        if frame.no_user not in (0, 1) or frame.verbose.combined.convergence_valid not in (0, 1):
            raise ValueError("SDK boolean fields must be 0 or 1")
        if not 0 <= frame.verbose.improvements.count <= 10:
            raise ValueError("SDK improvement count must be in 0..10")
    elif not isinstance(frame, (LipWire,LipWireV1)):
        raise TypeError("Expected an SDK eye or lip frame")
    finite_fields(frame)

def frame_directory():
    override = os.environ.get("SRANIPAL_LINUX_FRAME_DIR")
    if override:
        return Path(override)
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise RuntimeError("Set XDG_RUNTIME_DIR or SRANIPAL_LINUX_FRAME_DIR")
    return Path(runtime) / "sranipal-linux"

def publish(frame, directory=None, *, preview=None, eye_aux=None):
    """Atomically publish one final SDK frame. Requires a little-endian x64 host."""
    _publish_frame(frame,directory,preview=preview,eye_aux=eye_aux)

def _publish_frame(frame, directory=None, *, preview=None, eye_aux=None):
    _check_host()
    validate_frame(frame)
    if isinstance(frame, EyeDataV2):
        kind, name = 2, "eye"
    elif isinstance(frame, LipWire):
        kind, name = 3, "lip"
    elif isinstance(frame, LipWireV1):
        kind, name = 4, "lip-v1"
    else:
        raise TypeError("Expected EyeDataV2, LipWire or LipWireV1 for publication")
    if preview is not None:
        if kind not in (3,4) or not isinstance(preview,bytes) or len(preview)!=320000:
            raise ValueError('Lip preview must contain exactly 800x400 grayscale bytes')
    if eye_aux is not None:
        if kind!=2 or not isinstance(eye_aux,bytes) or len(eye_aux) not in (EYE_VERBOSE_END, EYE_IMAGE_END, EYE_PREDICTION_END):
            raise ValueError('Expected an eye measurement or a complete eye image payload')
        if len(eye_aux) == EYE_VERBOSE_END and eye_aux != bytes(frame.verbose):
            raise ValueError('Wearable-only payload must match the published measurements')
    root = Path(directory) if directory is not None else frame_directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
        raise PermissionError("Frame directory must be owned by this user and not writable by others")
    payload = bytes(frame)+(preview if preview is not None else b'')+(eye_aux if eye_aux is not None else b'')
    packet = struct.pack("<8sIIQ", b"SRLINUX1", kind, len(payload), time.monotonic_ns()) + payload
    fd, temporary = tempfile.mkstemp(prefix=".frame-", dir=root)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(packet)
            info=os.fstat(stream.fileno())
        os.replace(temporary, root / (name + ".frame"))
        return (info.st_dev,info.st_ino)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
