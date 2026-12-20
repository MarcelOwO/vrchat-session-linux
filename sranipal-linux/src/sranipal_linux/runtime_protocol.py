"""Recovered ViveSR client request-header and registration serialization.

This is host-runtime IPC, separate from Tobii USB framing. No transport is
opened here. Reply routing, nanomsg lifecycle and module RPC remain unfinished.
"""
from dataclasses import dataclass
from enum import IntEnum
import struct

_HEADER=struct.Struct('<I5H')

# A registration may offer the facial subset independently of full eye+facial snapshots.
SNAPSHOT_OFFER = b'0.1.0-linux;SRSNAP1'
FACIAL_SNAPSHOT_OFFER = 0x4c46
EYE_SNAPSHOT_PROBE = 0x4c45
FACIAL_SNAPSHOT_ACK = b'SRLIP001'
FULL_SNAPSHOT_ACK = b'SRSNAP01'
SNAPSHOT_COMMAND = 0x4c53

def _unsigned(value,bits):
    if type(value) is not int or not 0<=value<1<<bits:
        raise ValueError(f'Expected uint{bits}')
    return value

@dataclass(frozen=True)
class RuntimeRequestHeader:
    process_id: int
    sequence: int
    command: int
    field0: int=0
    field1: int=0
    field2: int=0

    def encode(self):
        return _HEADER.pack(_unsigned(self.process_id,32),
            *(_unsigned(value,16) for value in (self.sequence,self.command,self.field0,self.field1,self.field2)))

    @classmethod
    def decode(cls,data):
        if not isinstance(data,bytes) or len(data)!=_HEADER.size:raise ValueError('Expected 14-byte runtime header')
        return cls(*_HEADER.unpack(data))

class RuntimeRequestIds:
    """Original client's 16-bit sequence arithmetic, including rollover zero."""
    def __init__(self,initial=0):self._value=_unsigned(initial,16)
    def next(self):
        self._value=(self._value+1)&0xffff
        return self._value

def context_registration(process_id,sequence,client_version):
    """Type-1 header followed by explicit client-version bytes, without NUL.

    The original appends its own DLL ProductVersion, falling back to
    unknown_version. A replacement should identify its own version. The 128
    byte bound is a Linux encoder constraint, not an original limit.
    """
    if (not isinstance(client_version,str) or not 1<=len(client_version)<=128 or
        not client_version.isascii() or '\0' in client_version):
        raise ValueError('Expected bounded nonempty ASCII client version')
    return RuntimeRequestHeader(process_id,sequence,1).encode()+client_version.encode('ascii')


def registration_reply(callback: bytes, sequence: int) -> int | None:
    """Read the signed status for a matching client callback sequence.

    ViveSR_Client at RVA 0x3120 consumes a signed little-endian int16 key
    and copies the remaining bytes. RVA 0x30d0 takes the first int32 of the
    matched payload. Compare the 16 wire bits to the outgoing counter.
    """
    _unsigned(sequence, 16)
    if not isinstance(callback, bytes) or len(callback) < 2:
        raise ValueError('Missing runtime reply sequence')
    received, = struct.unpack_from('<H', callback)
    if received != sequence:
        return None
    if len(callback) < 6:
        raise ValueError('Missing registration status')
    return struct.unpack_from('<i', callback, 2)[0]


@dataclass(frozen=True)
class ModuleInfo:
    """Twenty-byte ViveSR module record, including its SDK status field."""
    record: bytes

    def __post_init__(self):
        if not isinstance(self.record, bytes) or len(self.record) != 20:
            raise ValueError("Expected a twenty-byte module-information record")

    @property
    def public_status(self):
        state, = struct.unpack_from("<h", self.record, 4)
        if state in (1, 3):
            return 1
        return 2 if state == 2 else 0


def module_info_request(process_id, sequence, module_id):
    if type(module_id) is not int or not -(1 << 31) <= module_id < (1 << 31):
        raise ValueError("Expected a signed 32-bit module ID")
    header = RuntimeRequestHeader(process_id, sequence, 21, module_id & 0xffff)
    # The client sends 34 bytes. Only the first 14 carry initialized request
    # fields. Use zeros for the trailing space in the Linux request.
    return header.encode() + bytes(20)

class ModuleCommand(IntEnum):
    INITIALIZE = 11
    START = 12
    STOP = 13
    RELEASE = 14
    DESTROY = 15


def module_command_request(process_id, sequence, command, module_id):
    if type(module_id) is not int or not -(1 << 31) <= module_id < (1 << 31):
        raise ValueError("Expected a signed 32-bit module ID")
    command = ModuleCommand(command)
    return RuntimeRequestHeader(process_id, sequence, int(command), module_id & 0xffff).encode()


def module_link_request(process_id, sequence, source, destination, mode):
    fields = (source, destination, mode)
    if any(type(value) is not int or not -(1 << 31) <= value < (1 << 31) for value in fields):
        raise ValueError("Expected signed 32-bit module-link arguments")
    return RuntimeRequestHeader(process_id, sequence, 16, *(value & 0xffff for value in fields)).encode()
