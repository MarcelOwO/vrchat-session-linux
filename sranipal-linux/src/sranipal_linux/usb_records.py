"""USB identity/setup records; no open, ioctl or device commands."""
import struct
from .wire_backend import wire_backend

def info_request(*,backend=None):
    if wire_backend(backend)=='rust':
        from .rust_usb import transform
        return transform(2)
    return struct.pack('<6I',1,0,1,4,0,0)

def control_setup(kind,channel=0,*,backend=None):
    if type(kind) is not int or kind not in (1,2,3,4):raise ValueError('Unknown USB control request')
    if kind in (3,4) and (type(channel) is not int or not 0<=channel<12):raise ValueError('Expected channel index 0..11')
    if wire_backend(backend)=='rust':
        from .rust_usb import transform
        return struct.unpack('<BBHHH',transform(3,kind,struct.pack('<I',channel) if kind in (3,4) else b''))
    return {1:(0x41,0x30,0,0,24),2:(0xc1,0x30,0,0,512),3:(0x41,0x41,channel,0,0),4:(0x41,0x42,channel,0,0)}[kind]

def validate_descriptor(data,*,backend=None):
    if not isinstance(data,bytes) or len(data)!=18:raise ValueError('Invalid USB device descriptor')
    if wire_backend(backend)=='rust':
        from .rust_usb import transform
        transform(4,data=data);return
    if data[:2]!=b'\x12\x01':raise ValueError('Invalid USB device descriptor')
    if struct.unpack_from('<HH',data,8)!=(0x2104,0x020f):raise ValueError('Selected device is not the supported Tobii 2104:020f profile')

def connection_topology(data,*,backend=None):
    if not isinstance(data,bytes) or len(data)!=24:raise ValueError('Incomplete USB port path from kernel')
    if wire_backend(backend)=='rust':
        from .rust_usb import transform
        return transform(5,data=data).decode('ascii')
    size,bus,_,_,depth,ports=struct.unpack('<IIIIB7s',data)
    if not bus or not 1<=depth<=len(ports) or size<17+depth or 0 in ports[:depth]:raise ValueError('Incomplete USB port path from kernel')
    return f'{bus}-'+'.'.join(str(p) for p in ports[:depth])
