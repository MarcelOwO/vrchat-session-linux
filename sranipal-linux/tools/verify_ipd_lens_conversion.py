#!/usr/bin/env python3
"""Compare HTC IPD lens vectors against isolated original instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
from unicorn.x86_const import UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_RSP,UC_X86_REG_RIP,UC_X86_REG_MXCSR
from sranipal_linux.tobii_commands import lens_vectors_from_ipd

EXPECTED='ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected camera DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    # Isolate the arithmetic from the Windows security-cookie handler.
    uc.mem_write(base+0xd3b0,b'\xc3')
    data,stack,stop=0x20000000,0x30000000,0x40000000
    for address,size in ((data,0x10000),(stack,0x10000),(stop,0x1000)):uc.mem_map(address,size)
    uc.reg_write(UC_X86_REG_MXCSR,0x1f80)
    rng=random.Random(0x29d0)
    values=[0.,-0.,.064,.072,-.05,1e-30]+[rng.uniform(-2000,2000) for _ in range(1000)]
    for index,value in enumerate(values):
        uc.mem_write(data,bytes(64));uc.mem_write(data+0x100,bytes([0x5a])*24)
        uc.mem_write(data+0x10,struct.pack('<Q',data+0x200));uc.mem_write(data+0x200,struct.pack('<f',value))
        rsp=stack+0xff08;uc.mem_write(rsp,struct.pack('<Q',stop))
        uc.reg_write(UC_X86_REG_RSP,rsp);uc.reg_write(UC_X86_REG_RCX,data+0x100);uc.reg_write(UC_X86_REG_RDX,data)
        uc.emu_start(base+0x29d0,stop,count=10000)
        expected=struct.pack('<6f',*(lens_vectors_from_ipd(value)[0]+lens_vectors_from_ipd(value)[1]))
        if uc.reg_read(UC_X86_REG_RIP)!=stop or bytes(uc.mem_read(data+0x100,24))!=expected:
            raise AssertionError(f'Lens conversion differs at case {index}')
    return {'camera_dll_sha256':EXPECTED,'cases':len(values),'all_six_floats_bit_exact':True,
            'source_input_units_verified':False,'hardware_commands_sent':False,'hardware_verified':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.dll);Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
