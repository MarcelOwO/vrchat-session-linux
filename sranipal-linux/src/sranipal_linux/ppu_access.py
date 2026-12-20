"""Platform-service PPU startup exchange recovered from the supplied runtime.

The Windows USB tracker checks this state before unit information. It only
authorizes when the first field is nonzero and the third is zero. The numeric
fields remain observations; their wider device-side meaning is unverified.
"""
from dataclasses import dataclass
import hashlib
import hmac
import struct
from .control_backend import control_backend

from .eye_capture import _Reader, _blob, _vector
from .tobii_commands import TobiiCommand, _typed_uint


# The reference passes these 32 ASCII bytes, not a decoded hexadecimal key.
_PPU_KEY = b'aaaaaaaabbbbbbbbccccccccdddddddd'


@dataclass(frozen=True)
class PpuState:
    enabled: int
    feature_id: int
    access_state: int

    @property
    def authorization_required(self):
        return self.enabled != 0 and self.access_state == 0


def ppu_state_query(message_id,*,backend=None):
    from .tobii_commands import _empty
    return _empty(1600,message_id,backend)


def decode_ppu_state(payload,*,backend=None):
    if control_backend(backend)=='rust':
        from .rust_control import transform
        from .eye_capture import ProtocolError
        return PpuState(*struct.unpack('<III',transform(2,1600,payload,error=ProtocolError)))
    reader = _Reader(payload)
    result = PpuState(reader.uint(), reader.uint(), reader.uint())
    reader.finish()
    return result


def ppu_challenge(message_id, feature_id,*,backend=None):
    if control_backend(backend)=='rust':
        from .rust_control import command,uint_args
        return command(1900,message_id,uint_args(feature_id))
    return TobiiCommand(1900, message_id, _typed_uint(feature_id) + _vector([0]))


def ppu_authorization(message_id, payload,*,backend=None):
    if control_backend(backend)=='rust':
        from .rust_control import transform
        from .eye_capture import ProtocolError
        return TobiiCommand(1910,message_id,transform(4,1,payload,error=ProtocolError))
    reader = _Reader(payload)
    feature_id, slot = reader.uint(), reader.uint()
    challenge = reader.blob()
    reader.finish()
    # The enclosing service framer bounds the response. The original accepts
    # an empty challenge and uses the feature/slot returned by the device.
    digest = hmac.new(_PPU_KEY, challenge, hashlib.md5).digest()
    return TobiiCommand(1910, message_id,
                        _typed_uint(feature_id) + _typed_uint(slot) + _blob(digest))
