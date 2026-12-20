#!/usr/bin/env python3
"""Compare stream-engine eye conversion with isolated x64 instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
from unicorn.x86_const import UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_RSP,UC_X86_REG_RIP,UC_X86_REG_RBX,UC_X86_REG_RSI,UC_X86_REG_RBP
from sranipal_linux.eye_measurements import engine_eye_from_service,engine_wearable_from_service,htc_callback_from_engine

EXPECTED='480be64f6c8837efbe3f302db336de64d51f8084c280af96d7e509dd2911bfc9'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected stream engine')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    data,stack,stop=0x20000000,0x30000000,0x40000000
    for address,size in ((data,0x40000),(stack,0x10000),(stop,0x1000)):uc.mem_map(address,size)
    rng=random.Random(0x2be10)
    for index in range(2000):
        source=bytearray(rng.randbytes(72));initial=rng.randbytes(72)
        for offset in (0,0x10,0x20,0x28,0x30,0x3c):
            struct.pack_into('<I',source,offset,rng.choice((0,1,2,0xffffffff)))
        uc.mem_write(data,bytes(source));uc.mem_write(data+0x100,initial)
        rsp=stack+0xff08;uc.mem_write(rsp,struct.pack('<Q',stop))
        uc.reg_write(UC_X86_REG_RSP,rsp);uc.reg_write(UC_X86_REG_RCX,data+0x100);uc.reg_write(UC_X86_REG_RDX,data)
        uc.emu_start(base+0x2be10,stop,count=1000)
        if uc.reg_read(UC_X86_REG_RIP)!=stop or bytes(uc.mem_read(data+0x100,72))!=engine_eye_from_service(source,initial):
            raise AssertionError(f'Engine conversion differs at case {index}')
    for index in range(1000):
        source=bytearray(rng.randbytes(252));initial=rng.randbytes(248)
        for offset in (0x10,0x20,0x30,0x38,0x40,0x4c,0x58,0x68,0x78,0x80,0x88,0x94,0xa0,0xb0,0xc0,0xf4,0xf8):
            struct.pack_into('<I',source,offset,rng.choice((0,1,2,0xffffffff)))
        for n in range(10):struct.pack_into('<I',source,0xc8+n*4,rng.randrange(8))
        struct.pack_into('<I',source,0xf0,index%11)
        uc.mem_write(data,bytes(source));uc.mem_write(data+0x100,initial)
        rsp=stack+0xfe00;uc.mem_write(rsp+0x48,struct.pack('<Q',data+0xf0))
        uc.reg_write(UC_X86_REG_RSP,rsp);uc.reg_write(UC_X86_REG_RBX,data);uc.reg_write(UC_X86_REG_RSI,0)
        uc.reg_write(UC_X86_REG_RDX,data+0x10)
        uc.emu_start(base+0x25e83,base+0x25f33,count=10000)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x25f33:raise AssertionError('Engine initial block did not finish')
        uc.emu_start(base+0x2602b,base+0x260e0,count=10000)
        actual=bytes(uc.mem_read(data+0x100,248));expected=engine_wearable_from_service(source,initial)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x260e0 or actual!=expected:
            offsets=[hex(i) for i,(a,b) in enumerate(zip(actual,expected)) if a!=b]
            raise AssertionError(f'Engine wearable callback differs at case {index}: {offsets}')
    for index in range(1000):
        source=bytearray(rng.randbytes(248));initial=rng.randbytes(260)
        count=index%11;struct.pack_into('<I',source,0xe8,count)
        for n in range(10):struct.pack_into('<I',source,0xc0+n*4,rng.randrange(8))
        offset=rng.randrange(-(1<<63),1<<63)
        uc.mem_write(data,bytes(source));uc.mem_write(data+0x10000+0x13db0,struct.pack('<q',offset))
        rsp=stack+0x8000;uc.mem_write(rsp+0x20,initial)
        uc.reg_write(UC_X86_REG_RSP,rsp);uc.reg_write(UC_X86_REG_RBP,rsp+0x100)
        uc.reg_write(UC_X86_REG_RCX,data);uc.reg_write(UC_X86_REG_RDX,data+0x10000)
        uc.emu_start(base+0x1593e2,base+0x1596d3,count=10000)
        actual=bytes(uc.mem_read(rsp+0x20,260));expected=htc_callback_from_engine(source,clock_offset=offset,initial=initial)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x1596d3 or actual!=expected:
            offsets=[hex(i) for i,(a,b) in enumerate(zip(actual,expected)) if a!=b]
            raise AssertionError(f'HTC callback expansion differs at case {index}: {offsets}')
    return {'engine_sha256':EXPECTED,'source_rva':'0x2be10','cases':2000,
            'all_output_bytes_match_including_padding':True,
            'wearable_callback_numeric_cases':1000,
            'wearable_callback_all_248_bytes_match':True,
            'htc_callback_expansion_cases':1000,'all_260_callback_bytes_match':True,
            'callback_boundary_end_to_end_verified':False,'hardware_verified':False,'hardware_commands_sent':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.dll);Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
