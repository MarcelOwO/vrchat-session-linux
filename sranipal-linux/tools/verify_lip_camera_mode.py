#!/usr/bin/env python3
"""Compare facial camera mode decoding with isolated original instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
from unicorn.x86_const import UC_X86_REG_RBX,UC_X86_REG_R15,UC_X86_REG_RSI,UC_X86_REG_RIP
from sranipal_linux.lip_camera import packing_mode_from_command_buffer

EXPECTED='9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected camera DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    buffer=0x20000000;uc.mem_map(buffer,0x1000)
    for status in range(256):
        for value in range(256):
            data=bytearray(64);data[3]=status;data[8]=value
            uc.mem_write(buffer,bytes(data));uc.reg_write(UC_X86_REG_RBX,buffer)
            uc.reg_write(UC_X86_REG_R15,0)
            uc.emu_start(base+0x2c91,base+0x2ca8,count=12)
            if uc.reg_read(UC_X86_REG_RIP)!=base+0x2ca8:raise AssertionError('Unexpected instruction path')
            actual=bool(uc.reg_read(UC_X86_REG_RSI)&0xffffffff)
            if actual!=packing_mode_from_command_buffer(bytes(data)):
                raise AssertionError(f'Mismatch for type {status}, value {value}')
    return {'dll_sha256':EXPECTED,'cases':65536,
            'method':'Isolated command-buffer selection instructions at RVA 0x2c91..0x2ca8; source converts result to bool at 0x2cda..0x2ce3',
            'original_command_bytes':'a260040180181114',
            'scope':'No helper, device transport, Windows runtime, or hardware behavior executed or verified'}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll');parser.add_argument('--output',required=True)
    args=parser.parse_args();result=verify(args.dll)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
