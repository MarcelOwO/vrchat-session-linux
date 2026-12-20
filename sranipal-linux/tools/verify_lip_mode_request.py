#!/usr/bin/env python3
"""Compare facial mode-read request headers with isolated source instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import (UC_X86_REG_RBX,UC_X86_REG_R14,UC_X86_REG_RIP,
    UC_X86_REG_RSP,UC_X86_REG_RSI,UC_X86_REG_RDI,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8)
from sranipal_linux.lip_camera import build_camera_mode_request,packing_mode_from_query_response

EXPECTED='9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77'

def verify(path):
    blob=Path(path).read_bytes();digest=hashlib.sha256(blob).hexdigest()
    if digest!=EXPECTED:raise ValueError('Unexpected facial camera DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    memory=0x20000000;uc.mem_map(memory,0x10000)
    rng=random.Random(321);cases=0
    for _ in range(256):
        length=rng.randint(17,512);chunk=rng.randint(1,65535)
        uc.mem_write(base+0xc820,chunk.to_bytes(2,'little'))
        uc.mem_write(memory,bytes(length));uc.mem_write(memory+0x1000,bytes.fromhex('a260040180181114')+bytes(56))
        uc.reg_write(UC_X86_REG_RBX,memory);uc.reg_write(UC_X86_REG_R14,memory+0x1000)
        uc.emu_start(base+0x4cd1,base+0x4d8e,count=200)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x4d8e:raise AssertionError('Unexpected control flow')
        if bytes(uc.mem_read(memory,length))!=build_camera_mode_request(length):raise AssertionError('Request mismatch')
        cases+=1
    current=[b'']
    def hook(machine,address,size,user):
        if address not in (base+0x4b80,base+0x79a6):return
        dst=machine.reg_read(UC_X86_REG_RCX)
        if address==base+0x4b80:machine.mem_write(dst,current[0][1:])
        else:
            src=machine.reg_read(UC_X86_REG_RDX);length=machine.reg_read(UC_X86_REG_R8)
            machine.mem_write(dst,bytes(machine.mem_read(src,length)))
        sp=machine.reg_read(UC_X86_REG_RSP)
        machine.reg_write(UC_X86_REG_RIP,int.from_bytes(machine.mem_read(sp,8),'little'))
        machine.reg_write(UC_X86_REG_RSP,sp+8)
    uc.hook_add(UC_HOOK_CODE,hook)
    for value in range(256):
        response=bytearray(rng.randbytes(64));response[0]=0x56;response[17]=value
        current[0]=bytes(response);uc.mem_write(memory,bytes(64))
        uc.mem_write(memory+0x1000,bytes.fromhex('a260040180181114')+bytes(56))
        for reg,val in ((UC_X86_REG_RBX,memory),(UC_X86_REG_R14,memory+0x1000),
                        (UC_X86_REG_RSP,memory+0x8000),(UC_X86_REG_RSI,0),(UC_X86_REG_RDI,1)):
            uc.reg_write(reg,val)
        uc.emu_start(base+0x4d8e,base+0x4dac,count=100)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x4dac:raise AssertionError('Unexpected response control flow')
        actual=bool(bytes(uc.mem_read(memory+0x1008,1))[0])
        if actual!=packing_mode_from_query_response(bytes(response)):raise AssertionError('Response mismatch')
    return {'dll_sha256':digest,'cases':cases,'response_cases':256,'source_range':'0x180004cd1..0x180004dac',
            'method':'Isolated request assembly, randomized positive negotiated chunk and report lengths',
            'limitations':'Assumes zero-filled allocation; response helper and memcpy are modeled, not executed; transport, setup and device are unverified',
            'hardware_accessed':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    a=p.parse_args();result=verify(a.dll);Path(a.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
