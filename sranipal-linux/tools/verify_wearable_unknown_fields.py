#!/usr/bin/env python3
"""Compare bounded unknown-field skipping against isolated service instructions."""
import hashlib
import json
from pathlib import Path
import random
import struct
import sys
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_PROT_READ,UC_PROT_WRITE,UC_PROT_EXEC,UC_HOOK_BLOCK
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX
from sranipal_linux.tobii_wearable import decode_wearable_payload

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
def typed(tag,value):return bytes([tag])+struct.pack('>I',len(value))+value
def desc(value):return typed(5,struct.pack('>I',value))
def field(identity,value):return desc(0x20bb9)+typed(2,struct.pack('>I',identity))+value

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong service artifact')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095,UC_PROT_READ|UC_PROT_EXEC)
    uc.mem_write(base,pe.get_memory_mapped_image())
    ctx,obj,buf,payload,stack,stop=0x20000000,0x20001000,0x20002000,0x20010000,0x30000000,0x40000000
    uc.mem_map(ctx,0x20000,UC_PROT_READ|UC_PROT_WRITE);uc.mem_map(stack,0x10000,UC_PROT_READ|UC_PROT_WRITE)
    uc.mem_map(stop,0x1000,UC_PROT_READ|UC_PROT_EXEC)
    section=next(s for s in pe.sections if s.Name.rstrip(b'\0')==b'.text')
    low,high=base+section.VirtualAddress,base+section.VirtualAddress+section.Misc_VirtualSize
    def guard(uc,address,size,_):
        if not low<=address<high:raise RuntimeError(f'Parser escaped source text at {address:#x}')
    uc.hook_add(UC_HOOK_BLOCK,guard)
    rng=random.Random(3918100)
    def value(depth):
        if depth and rng.randrange(3):
            children=[value(depth-1) for _ in range(rng.randrange(4))]
            return desc((len(children)<<16)|rng.randrange(65536))+b''.join(children)
        tag=rng.choice([0,1,2,3,4,6,7,255])
        return typed(tag,rng.randbytes(rng.randrange(24)))
    for case in range(200):
        unknown=field(rng.choice([0,34,65535,0xffffffff]),value(5))
        known=field(6,typed(3,struct.pack('>i',-65536)))
        packet=desc((2<<16)|0xbb8)+unknown+known
        decoded=decode_wearable_payload(packet)
        if len(decoded)!=1 or decoded[0].field_id!=6 or decoded[0].value!=-1.0:
            raise AssertionError(f'Independent decoder differs at {case}')
        uc.mem_write(ctx,bytes(0x1000));uc.mem_write(obj,bytes(0x100));uc.mem_write(buf,bytes(0x6000));uc.mem_write(payload,packet)
        uc.mem_write(ctx+0x438,struct.pack('<I',len(packet)));uc.mem_write(ctx+0x440,struct.pack('<II',0,payload));uc.mem_write(ctx+0x470,struct.pack('<I',buf))
        sp=stack+0xff00;uc.mem_write(sp,struct.pack('<III',stop,ctx,obj));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x417b70,stop,timeout=1000000,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX)!=0:
            raise AssertionError(f'Source parser failed at {case}')
        if struct.unpack('<I',uc.mem_read(ctx+0x440,4))[0]!=len(packet):raise AssertionError('Source consumed different length')
        entry=buf+0x208+0x210
        if struct.unpack('<I',uc.mem_read(entry,4))[0]!=6 or bytes(uc.mem_read(entry+0x10,4))!=struct.pack('<f',-1):
            raise AssertionError('Source failed to decode subsequent known field')
    return {'service_sha256':EXPECTED,'synthetic_packets':200,'matches':True,
            'scope':'unknown typed values and nested descriptor skip followed by known field',
            'device_calls_executed':False,'hardware_verified':False}

if __name__=='__main__':
    report=verify(sys.argv[1]);Path(sys.argv[2]).write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report,indent=2))
