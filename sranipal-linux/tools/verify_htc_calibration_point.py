#!/usr/bin/env python3
"""Compare calibration target conversion with the original x64 instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64
from unicorn.x86_const import UC_X86_REG_RSP, UC_X86_REG_MXCSR
from sranipal_linux.tobii_commands import calibration_point_from_htc

def verify(path):
    blob=Path(path).read_bytes()
    pe=pefile.PE(data=blob)
    base=pe.OPTIONAL_HEADER.ImageBase
    # Check both instructions and constants so another DLL cannot silently
    # become the reference for this isolated instruction sequence.
    image=pe.get_memory_mapped_image()
    if image[0xe018:0xe01c]!=struct.pack('<f',1000.0) or image[0xe030:0xe034]!=bytes.fromhex('00000080'):
        raise ValueError('Unexpected reference constants')
    uc=Uc(UC_ARCH_X86,UC_MODE_64)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,image)
    stack=0x30000000
    uc.mem_map(stack,0x10000)
    uc.reg_write(UC_X86_REG_MXCSR,0x1f80)
    rng=random.Random(0x48a6)
    points=[(0.,-0.,1.),(.1,-.2,.3),(-1e-30,1e-30,-0.)]
    points.extend(tuple(rng.uniform(-1000,1000) for _ in range(3)) for _ in range(1000))
    for index,point in enumerate(points):
        rsp=stack+0x8000
        uc.mem_write(rsp+0x64,struct.pack('<3f',*point))
        uc.mem_write(rsp+0x80,bytes(12))
        uc.reg_write(UC_X86_REG_RSP,rsp)
        uc.emu_start(base+0x48a6,base+0x48f2,count=100)
        expected=struct.pack('<3f',*calibration_point_from_htc(point))
        if bytes(uc.mem_read(rsp+0x80,12))!=expected:
            raise AssertionError(f'Point conversion differs at case {index}')
    return {'eye_camera_module_sha256':hashlib.sha256(blob).hexdigest(),
            'instruction_range':'0x1800048a6..0x1800048f2',
            'cases':len(points),'all_components_bit_exact':True,
            'hardware_commands_sent':False,'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll')
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    result=verify(args.dll)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
