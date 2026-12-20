"""Source-derived calibration error mappings at distinct protocol layers.

The Stream Engine and raw USB status values are distinct namespaces.
"""
from . import rust_calibration
from .tobii_status import parser_error

_STREAM_ENGINE_TO_HTC=(0,1027,1025,1018,1031,1028,1022,1029,1,
                        1026,-2,1026,13,1030,1021,1017,1032,1005)

def htc_error_from_stream_engine(error, *, calibration=None):
    """Match EyeCameraDevice.dll's unsigned 32-bit switch/default behavior."""
    owner = getattr(calibration, '_native', None)
    if owner is not None:
        return rust_calibration.htc_error_from_stream_engine(error, owner=owner)
    if type(error) is not int or not -(1<<31)<=error<1<<32:
        raise ValueError('Expected a signed or unsigned 32-bit error value')
    value=error & 0xffffffff
    return _STREAM_ENGINE_TO_HTC[value] if value<len(_STREAM_ENGINE_TO_HTC) else 319

# TTP parser result -> platform transaction status, service VA 0x641520.
_PARSER_TO_PLATFORM=(0,1,1,1,1,1,1,1,1,2,2,7,1,2,11,2,1,9,3,1,1,10)
# Platform transaction status -> Stream Engine status, service VA 0x6315d0.
_PLATFORM_TO_STREAM=(0,1,3,2,7,1,1,10,7,4,1,11)
CALIBRATION_RESPONSE_OPCODES=frozenset((1010,1020,1030,1031,1060,1070,1080,1081,1470))

def stream_error_from_calibration_response(opcode,status, *, calibration=None):
    """Translate a source-checked concrete USB command reply to Stream Engine.

    Start and lens map platform status 9 to 8; clear, 2D/3D collect/discard and compute
    map it to 9. Stop maps nonzero replies similarly, but a successful device
    stop triggers further service work, so zero alone returns None. This
    excludes transport failures and local client-side preconditions.
    """
    owner = getattr(calibration, '_native', None)
    if owner is not None:
        return rust_calibration.stream_error_from_calibration_response(opcode, status, owner=owner)
    if type(opcode) is not int or opcode not in CALIBRATION_RESPONSE_OPCODES:
        raise ValueError('Calibration response opcode is not source checked')
    platform = _PARSER_TO_PLATFORM[parser_error(status)]
    if opcode==1020 and platform==0:return None
    return (8 if opcode in (1010,1470) else 9) if platform==9 else _PLATFORM_TO_STREAM[platform]

def htc_error_from_calibration_response(opcode,status, *, calibration=None):
    owner = getattr(calibration, '_native', None)
    if owner is not None:
        return rust_calibration.htc_error_from_calibration_response(opcode, status, owner=owner)
    error=stream_error_from_calibration_response(opcode,status)
    return None if error is None else htc_error_from_stream_engine(error)

def htc_error_from_stop_restore_response(status, *, calibration=None):
    """Map an opcode-1110 device reply in the stop-handler restore path.

    The USB restore virtual method converts the reply to transaction status;
    the stop handler special-cases 9, then converts other statuses through
    the Stream Engine and HTC mappings. This does not cover preflight failures,
    missing responses, or other callers of the apply command.
    """
    owner = getattr(calibration, '_native', None)
    if owner is not None:
        return rust_calibration.htc_error_from_stop_restore_response(status, owner=owner)
    platform = _PARSER_TO_PLATFORM[parser_error(status)]
    stream=9 if platform==9 else _PLATFORM_TO_STREAM[platform]
    return htc_error_from_stream_engine(stream)
