"""Transport plumbing for the explicit experimental USB wire profile.

USB length conventions must be supplied from a known profile/capture. This
does not negotiate firmware, authenticate, wake the headset or imply tracking.
The separate inner service parser is source-checked; outer framing is not yet
hardware-verified. No transfer occurs until a caller invokes request/poll.
"""
from dataclasses import dataclass
import struct
import time
from .wire_backend import wire_backend
from .tobii_protocol import MAX_MESSAGE_BYTES,RequestBroker,RequestDeadlineExpired,ServiceProtocolError,decode_service_message,ServiceFramer

def platform_usb_writes(inner,*,channel,backend=None):
    """Build source-service USB OUT fragments for an explicitly chosen channel.

    The second word is the body length, not the total transfer length. The
    service limits fragments to 4087 bytes and shortens a multiple of 512 by
    one byte. Channel allocation and hardware behavior remain unverified.
    """
    if type(channel) is not int or not 0<=channel<12:raise ValueError('Expected USB channel index 0..11')
    selected=wire_backend(backend)
    if selected=='rust':
        from .rust_wire import platform_writes
        return platform_writes(inner,channel)
    decode_service_message(inner,backend=selected)
    chunks=[];offset=0
    while offset<len(inner):
        count=min(len(inner)-offset,0xff7)
        if count%512==0:count-=1
        chunks.append(struct.pack('<II',channel,count)+inner[offset:offset+count])
        offset+=count
    return tuple(chunks)

class PlatformUsbFramer:
    """Reassemble source-service USB IN envelopes and inner messages.

    The incoming first word is a channel bitmask; the second includes the
    eight-byte envelope. The service dispatches its payload incrementally to
    each selected channel. A caller chooses which channel this instance owns.
    """
    def __init__(self,*,channel,backend=None):
        if type(channel) is not int or not 0<=channel<12:raise ValueError('Expected USB channel index 0..11')
        self.channel = channel
        self.wire_backend=wire_backend(backend)
        from .rust_wire import RustFramer
        self._native=RustFramer(4,channel) if self.wire_backend=='rust' else None
        self.inner = ServiceFramer(backend='python')
        self._header = bytearray()
        self._mask = 0
        self._remaining = 0

    def reset(self):
        if self._native is not None:self._native.reset()
        self._header.clear()
        self._remaining = self._mask = 0
        self.inner.reset()

    def feed(self,data):
        if not isinstance(data,(bytes,bytearray,memoryview)):raise TypeError('Expected USB bytes')
        if self._native is not None:return self._native.feed(data)
        incoming = memoryview(data)
        messages = []
        try:
            while incoming:
                if not self._remaining:
                    count = min(len(incoming), 8-len(self._header))
                    self._header.extend(incoming[:count])
                    incoming = incoming[count:]
                    if len(self._header) < 8:
                        break
                    self._mask, total = struct.unpack('<II', self._header)
                    self._header.clear()
                    if not 9 <= total <= MAX_MESSAGE_BYTES+8:
                        raise ServiceProtocolError('Invalid USB envelope size')
                    self._remaining = total-8
                count = min(self._remaining, len(incoming))
                if self._mask & (1 << self.channel):
                    messages.extend(UsbServiceMessage(self._mask, msg) for msg in self.inner.feed(incoming[:count]))
                self._remaining -= count
                incoming = incoming[count:]
        except ServiceProtocolError:
            self.reset();raise
        return messages
    def close(self):
        if self._native is not None:self._native.close()
        else:self.reset()
        self.inner.close()

    def finish(self):
        if self._native is not None:return self._native.finish()
        if self._header or self._remaining:raise ServiceProtocolError('Truncated USB envelope')
        self.inner.finish()

def _mode(mode):
    if mode not in ('total','excludes-prefix'):raise ValueError('Select an explicit USB length mode')
    return mode

def wrap_service_message(inner,*,length_mode,direction=0,backend=None):
    _mode(length_mode)
    if type(direction) is not int or not 0<=direction<=0xffffffff:raise ValueError('Invalid USB direction')
    selected=wire_backend(backend)
    if selected=='rust':
        from .rust_wire import transform
        return transform(3 if length_mode=='total' else 4,inner,direction)
    decode_service_message(inner,backend=selected)
    total=len(inner)+8
    return struct.pack('<II',direction,total if length_mode=='total' else len(inner))+inner

@dataclass(frozen=True)
class UsbServiceMessage:
    direction: int
    message: object

class UsbServiceFramer:
    def __init__(self,*,length_mode,backend=None):
        self.length_mode=_mode(length_mode);self._buffer=bytearray()
        self.wire_backend=wire_backend(backend)
        from .rust_wire import RustFramer
        self._native=RustFramer(2 if length_mode=='total' else 3) if self.wire_backend=='rust' else None

    def reset(self):
        if self._native is not None:self._native.reset()
        self._buffer.clear()

    def close(self):
        if self._native is not None:self._native.close()
        self._buffer.clear()

    def feed(self,data):
        if not isinstance(data,(bytes,bytearray,memoryview)):raise TypeError('Expected USB bytes')
        if self._native is not None:return self._native.feed(data)
        incoming=memoryview(data);messages=[]
        try:
            while incoming:
                count=min(len(incoming),MAX_MESSAGE_BYTES+8-len(self._buffer))
                if not count:raise ServiceProtocolError('USB message exceeds budget')
                self._buffer.extend(incoming[:count]);incoming=incoming[count:]
                while len(self._buffer)>=8:
                    direction,length=struct.unpack_from('<II',self._buffer)
                    total=length+(8 if self.length_mode=='excludes-prefix' else 0)
                    if not 32<=total<=MAX_MESSAGE_BYTES+8:raise ServiceProtocolError('Invalid USB envelope size')
                    if len(self._buffer)<total:break
                    raw=bytes(self._buffer[8:total]);del self._buffer[:total]
                    messages.append(UsbServiceMessage(direction,decode_service_message(raw,backend=self.wire_backend)))
        except ServiceProtocolError:
            self.reset();raise
        return messages

    def finish(self):
        if self._native is not None:return self._native.finish()
        if self._buffer:raise ServiceProtocolError('Truncated USB envelope')

@dataclass(frozen=True)
class LinkBatch:
    responses: tuple
    events: tuple
    rejected_responses: tuple
    expired_requests: tuple
    ordered_packets: tuple | None = None

class ServiceLink:
    """Single-threaded request/event link with explicit transport ownership.

    Requests are not automatically retried after any write error. Closing
    retires pending requests and clears buffered bytes. Reconnection needs a
    new link and a fresh device-initialization sequence from its owner.
    """
    def __init__(self,transport,*,incoming_length_mode=None,outgoing_length_mode=None,clock=time.monotonic,timeout=30,
                 platform_channel=None,backend=None):
        self.wire_backend=wire_backend(backend)
        self.transport=transport;self.clock=clock
        self.platform_channel=platform_channel;self.platform_channel_open=False
        if platform_channel is None:
            self.framer=UsbServiceFramer(length_mode=incoming_length_mode,backend=self.wire_backend)
            self.outgoing_length_mode=_mode(outgoing_length_mode)
        else:
            if incoming_length_mode is not None or outgoing_length_mode is not None:
                raise ValueError('Do not mix platform channel with experimental length modes')
            self.framer=PlatformUsbFramer(channel=platform_channel,backend=self.wire_backend);self.outgoing_length_mode=None
        self.broker=RequestBroker(clock=clock,timeout=timeout,backend=self.wire_backend)
        self.closed=False

    def open_platform_channel(self,deadline):
        """Explicitly send the reference channel-open control request."""
        if self.closed or self.platform_channel is None:raise RuntimeError('No active platform channel')
        if self.platform_channel_open:raise RuntimeError('Platform channel already open')
        try:self.transport.open_channel(self.platform_channel,deadline)
        except BaseException:self.close();raise
        self.platform_channel_open=True

    def close_platform_channel(self,deadline):
        """Explicitly close a channel after all broker requests have ended."""
        if self.closed or not self.platform_channel_open:raise RuntimeError('Platform channel is not open')
        if self.broker.pending_count:raise RuntimeError('Requests are still pending')
        try:self.transport.close_channel(self.platform_channel,deadline)
        except BaseException:self.close();raise
        self.platform_channel_open=False

    def request(self,builder):
        if self.closed:raise RuntimeError('Service link is closed')
        if self.platform_channel is not None and not self.platform_channel_open:
            raise RuntimeError('Open the platform channel before requesting')
        command=self.broker.request(builder)
        try:
            inner=command.encode(backend=self.wire_backend)
            chunks=(wrap_service_message(inner,length_mode=self.outgoing_length_mode,backend=self.wire_backend),) if self.platform_channel is None else platform_usb_writes(inner,channel=self.platform_channel,backend=self.wire_backend)
            deadline=self.clock()+self.broker.timeout
            for raw in chunks:
                written=self.transport.write(raw,deadline)
                if written!=len(raw):raise OSError('Incomplete service message write; device outcome unknown')
        except BaseException:
            self.close()
            raise
        return command

    def poll(self,deadline):
        if self.closed:raise RuntimeError('Service link is closed')
        if self.platform_channel is not None and not self.platform_channel_open:
            raise RuntimeError('Open the platform channel before polling')
        try:
            data=self.transport.read(deadline)
            packets=self.framer.feed(data) if data is not None else []
        except BaseException:
            self.close();raise
        expired=list(self.broker.expire())
        responses=[];events=[];rejected=[];ordered=[]
        for packet in packets:
            message=packet.message
            if message.message_type==0x52:
                try:
                    responses.append(self.broker.accept(message))
                    ordered.append(packet)
                except RequestDeadlineExpired as error:
                    expired.append(error.pending);rejected.append((message,str(error)))
                except ServiceProtocolError as error:rejected.append((message,str(error)))
            elif message.message_type in (0x4e, 0x53):
                events.append(packet);ordered.append(packet)
            else:rejected.append((message,'Unsupported device message type'))
        return LinkBatch(tuple(responses),tuple(events),tuple(rejected),tuple(expired),tuple(ordered))

    def close(self):
        if self.closed:return
        self.closed=True
        try:self.broker.disconnect()
        finally:
            try:self.framer.close()
            finally:
                try:self.broker.close()
                finally:self.transport.close()

    def __enter__(self):return self
    def __exit__(self,*_):self.close()
