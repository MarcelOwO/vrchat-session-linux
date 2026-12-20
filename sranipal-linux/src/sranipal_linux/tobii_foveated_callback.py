"""Source-derived Tobii foveated callback-record conversion.

This transforms intermediate records only. Field semantics and any consumer
of the callback remain unverified; it does not produce SRanipal gaze data.
"""
import struct
from .tobii_wearable import DecodeError

def foveated_callback_record(native_record,initial=None,*,backend=None):
    """Translate 56-byte service record to the callback's 52-byte record.

    The numeric conversion copies the timestamp, maps known enum codes,
    zeroes 24 bytes, and copies the last 16 measurement bytes. For invalid
    enum codes the source leaves that field unchanged; ``initial`` allows
    callers to supply the previous stack bytes for conformance comparisons.
    """
    if not isinstance(native_record,bytes) or len(native_record)!=56:
        raise DecodeError('Expected 56-byte foveated native record')
    if initial is not None and (not isinstance(initial,bytes) or len(initial)!=52):
        raise DecodeError('Expected 52 initial bytes')
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_payload import callback
        return callback(2,native_record,initial)
    result=bytearray(initial if initial is not None else bytes(52))
    result[:8]=native_record[:8]
    code=struct.unpack_from('<I',native_record,8)[0]
    if code in (0,1,2):struct.pack_into('<I',result,8,code)
    result[12:36]=bytes(24)
    result[36:52]=native_record[36:52]
    return bytes(result)
