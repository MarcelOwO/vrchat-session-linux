#!/usr/bin/env python3
"""Compare unknown image-field skipping with isolated service instructions."""
import hashlib,json,random,struct,sys
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_BLOCK
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX
from sranipal_linux.limited_image_event import decode_limited_image_fields

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
def uint(value,tag=2):return typed(tag,struct.pack('>I',value))
def field(identity,value):return uint(0x20bb9,5)+uint(identity)+value

def verify(path):
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Wrong platform service')
    pe=pefile.PE(data=data);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    ctx,obj,buffer,payload,stack,stop=0x20000000,0x20001000,0x20002000,0x20010000,0x30000000,0x40000000
    uc.mem_map(ctx,0x20000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    section=next(s for s in pe.sections if s.Name.rstrip(b'\0')==b'.text')
    def guard(machine,address,size,user):
        if not base+section.VirtualAddress<=address<base+section.VirtualAddress+section.Misc_VirtualSize:
            raise RuntimeError(f'Parser escaped source text at {address:#x}')
    uc.hook_add(UC_HOOK_BLOCK,guard)
    rng=random.Random(0x508b)
    def value(depth):
        if depth and rng.randrange(3):
            children=[value(depth-1) for _ in range(rng.randrange(4))]
            return uint((len(children)<<16)|rng.randrange(65536),5)+b''.join(children)
        return typed(rng.choice([0,1,2,3,4,6,7,255]),rng.randbytes(rng.randrange(24)))
    for case in range(200):
        target=rng.randrange(2**32)
        packet=uint(0x20bb8,5)+field(rng.choice([0,16,65535,0xffffffff]),value(5))+field(3,uint(target))
        decoded=decode_limited_image_fields(packet)
        if len(decoded)!=1 or decoded[0].field_id!=3 or decoded[0].value!=target:
            raise AssertionError(f'Independent decoder differs at {case}')
        uc.mem_write(ctx,bytes(0x1000));uc.mem_write(obj,bytes(0x100));uc.mem_write(buffer,bytes(0x6000));uc.mem_write(payload,packet)
        uc.mem_write(ctx+0x438,struct.pack('<I',len(packet)));uc.mem_write(ctx+0x440,struct.pack('<II',0,payload))
        uc.mem_write(ctx+0x470,struct.pack('<II',buffer,0x6000))
        sp=stack+0xff00;uc.mem_write(sp,struct.pack('<III',stop,ctx,obj));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x414340,stop,timeout=1000000,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX):raise AssertionError(f'Source parser failed at {case}')
        if struct.unpack('<I',uc.mem_read(ctx+0x440,4))[0]!=len(packet):raise AssertionError('Different consumed length')
        entry=buffer+0x208+0x210
        if struct.unpack('<I',uc.mem_read(entry,4))[0]!=3 or struct.unpack('<I',uc.mem_read(entry+16,4))[0]!=target:
            raise AssertionError('Source failed to decode following known field')
    return {'service_sha256':EXPECTED,'source_parser':'0x414340','synthetic_packets':200,'matches':True,
            'scope':'unknown typed image values including nested descriptors, followed by known field',
            'hardware_verified':False}

if __name__=='__main__':
    result=verify(sys.argv[1]);Path(sys.argv[2]).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
