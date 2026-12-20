"""Bounded inner service framing, independent of USB envelope conventions.

Header and zero-prefix layout: service 1.16.36.0 VA418ca0..418eba.
The fifth header word is device status (dispatcher VA414f09), not reserved.
Request correlation and lifetime policy below are our host implementation.
"""
from dataclasses import dataclass
import math
import struct
import time
from .wire_backend import wire_backend

MAX_MESSAGE_BYTES=1024*1024

class ServiceProtocolError(ValueError):pass

@dataclass(frozen=True)
class ServiceMessage:
    message_type: int
    message_id: int
    channel: int
    opcode: int
    status: int
    payload: bytes

    def encode(self,*,backend=None):
        if wire_backend(backend)=='rust':
            from .rust_wire import encode
            return encode((self.message_type,self.message_id,self.channel,self.opcode,self.status),self.payload)
        body = bytes(2) + self.payload if self.payload else b''
        return struct.pack('>6I', self.message_type, self.message_id, self.channel,
                           self.opcode, self.status, len(body)) + body

    def calibration_reply(self):
        from .calibration import CalibrationReply
        if self.message_type!=0x52:raise ServiceProtocolError('Not a device response')
        return CalibrationReply(self.message_id,self.opcode,self.status,self.payload)

def decode_service_message(raw,*,backend=None):
    if not isinstance(raw,bytes) or not 24<=len(raw)<=MAX_MESSAGE_BYTES:
        raise ServiceProtocolError('Invalid service message size')
    if wire_backend(backend)=='rust':
        from .rust_wire import decode
        return decode(raw)
    kind,identity,channel,opcode,status,length=struct.unpack_from('>6I',raw)
    if length!=len(raw)-24:raise ServiceProtocolError('Service payload length mismatch')
    if length and (length<2 or raw[24:26]!=b'\0\0'):
        raise ServiceProtocolError('Unsupported service payload prefix')
    return ServiceMessage(kind,identity,channel,opcode,status,raw[26:] if length else b'')

class ServiceFramer:
    """Frame inner messages after the transport removes its own envelope."""
    def __init__(self,*,backend=None):
        self.wire_backend=wire_backend(backend)
        from .rust_wire import RustFramer
        self._native=RustFramer(1) if self.wire_backend=='rust' else None
        self._buffer=bytearray()

    def feed(self,data):
        if not isinstance(data,(bytes,bytearray,memoryview)):raise TypeError('Expected bytes')
        if self._native is not None:return [packet.message for packet in self._native.feed(data)]
        messages=[]
        incoming=memoryview(data)
        try:
            while incoming:
                count=min(len(incoming),MAX_MESSAGE_BYTES-len(self._buffer))
                if not count:raise ServiceProtocolError('Message exceeds storage budget')
                self._buffer.extend(incoming[:count]);incoming=incoming[count:]
                while len(self._buffer)>=24:
                    length=struct.unpack_from('>I',self._buffer,20)[0]
                    if length>MAX_MESSAGE_BYTES-24:raise ServiceProtocolError('Advertised message exceeds budget')
                    total=24+length
                    if len(self._buffer)<total:break
                    raw=bytes(self._buffer[:total]);del self._buffer[:total]
                    messages.append(decode_service_message(raw,backend=self.wire_backend))
        except ServiceProtocolError:
            self.reset()
            raise
        return messages

    def reset(self):
        if self._native is not None:self._native.reset()
        self._buffer.clear()

    def close(self):
        if self._native is not None:self._native.close()
        self._buffer.clear()

    def finish(self):
        if self._native is not None:return self._native.finish()
        if self._buffer:raise ServiceProtocolError('Truncated service stream')

@dataclass(frozen=True)
class PendingRequest:
    message_id: int
    opcode: int
    generation: int
    deadline: float

class RequestDeadlineExpired(TimeoutError):
    """A correlated response expired during acceptance."""
    def __init__(self,pending):
        super().__init__('Response deadline expired; device outcome unknown')
        self.pending=pending

class RequestBroker:
    """Bound pending work, reject stale replies, and never resend implicitly.

    Disconnect retires all pending requests. IDs are never reused in this
    broker's lifetime, so a late response cannot complete a newer request.
    Cancellation is local only; it does not claim device-side cancellation.
    """
    def __init__(self,*,clock=time.monotonic,timeout=30.0,max_pending=64,backend=None):
        if isinstance(timeout,bool) or not math.isfinite(timeout) or timeout<=0:
            raise ValueError('Expected finite positive timeout')
        if type(max_pending) is not int or not 1<=max_pending<=4096:raise ValueError('Invalid pending bound')
        self.wire_backend=wire_backend(backend)
        from .rust_wire import RustBrokerState
        self._native=RustBrokerState(max_pending) if self.wire_backend=='rust' else None
        self.clock=clock;self.timeout=timeout;self.max_pending=max_pending
        self.generation=0;self._next_id=1;self._pending={}

    def request(self,builder):
        if self._native is not None:
            metadata,_=self._native.action(1);identity=metadata[1]
        else:
            if len(self._pending)>=self.max_pending:raise RuntimeError('Too many pending requests')
            if self._next_id>0xffffffff:raise RuntimeError('Request identity space exhausted; replace session')
            identity=self._next_id
        from .control_backend import use_control_backend
        with use_control_backend(self.wire_backend):
            command=builder(identity)
        command.encode(backend=self.wire_backend)
        if command.message_id!=identity:raise ValueError('Builder changed assigned request identity')
        now=self._now()
        deadline=now+self.timeout
        if not math.isfinite(self.timeout) or self.timeout<=0 or not math.isfinite(deadline):
            raise ValueError('Expected finite positive timeout and resulting deadline')
        if self._native is not None:self._native.action(2,identity,command.opcode,now,self.timeout)
        else:self._pending[identity]=PendingRequest(identity,command.opcode,self.generation,deadline)
        self._next_id=identity+1
        return command

    @property
    def pending_count(self):
        if self._native is not None:return 0 if self._native.closed else self._native.action(7)[0][2]
        return len(self._pending)

    def _now(self):
        now=self.clock()
        if isinstance(now,bool) or not isinstance(now,(int,float)) or not math.isfinite(now):
            raise ValueError('Request clock must return finite seconds')
        return float(now)

    def accept(self,message):
        if not isinstance(message,ServiceMessage) or message.message_type!=0x52:
            raise ServiceProtocolError('Expected a response, not a stream event')
        if any(type(value) is not int or not 0<=value<=0xffffffff for value in (message.message_id,message.opcode)):
            raise ServiceProtocolError('Unrelated, cancelled, duplicate or stale response')
        if self._native is not None:
            _,items=self._native.action(8,message.message_id,message.opcode)
            if not items:raise ServiceProtocolError('Unrelated, cancelled, duplicate or stale response')
            metadata,items=self._native.action(3,message.message_id,message.opcode,self._now())
            if metadata[3]==1:raise ServiceProtocolError('Unrelated, cancelled, duplicate or stale response')
            if metadata[3]==2:raise RequestDeadlineExpired(items[0])
            return items[0],message
        pending=self._pending.get(message.message_id)
        if pending is None or pending.opcode!=message.opcode:
            raise ServiceProtocolError('Unrelated, cancelled, duplicate or stale response')
        if self._now()>=pending.deadline:
            del self._pending[message.message_id]
            raise RequestDeadlineExpired(pending)
        del self._pending[message.message_id]
        return pending,message

    def expire(self):
        now=self._now()
        if self._native is not None:return self._native.action(4,now=now)[1]
        expired=tuple(p for p in self._pending.values() if now>=p.deadline)
        for pending in expired:del self._pending[pending.message_id]
        return expired

    def cancel(self,message_id):
        if self._native is not None:
            if type(message_id) is not int or not 0<=message_id<=0xffffffff:return None
            _,items=self._native.action(5,identity=message_id)
            return items[0] if items else None
        return self._pending.pop(message_id,None)

    def disconnect(self):
        if self._native is not None:
            metadata,items=self._native.action(6);self.generation=metadata[0];return items
        retired=tuple(self._pending.values());self._pending.clear();self.generation+=1
        return retired

    def close(self):
        if self._native is not None:self._native.close()
