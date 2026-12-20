"""Decode the source service's device calibration-profile notification."""
import struct

def decode_uint32_notification(payload,*,backend=None):
    """Decode a single source type-2 uint32 notification value."""
    if not isinstance(payload,bytes) or len(payload)!=9:
        raise ValueError('Expected one calibration profile ID')
    from .control_backend import control_backend
    if control_backend(backend)=='rust':
        from .rust_control import transform
        return struct.unpack('<I',transform(2,3220,payload))[0]
    tag,length,value=struct.unpack('>BII',payload)
    if tag!=2 or length!=4:raise ValueError('Invalid calibration profile ID encoding')
    return value

def decode_calibration_profile_event(payload,*,backend=None):
    """Decode opcode 3220's single type-2 uint32 (source field 49)."""
    return decode_uint32_notification(payload,backend=backend)
