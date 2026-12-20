#!/usr/bin/env python3
"""Compare camera frame/clock metadata with isolated original stores."""
import argparse,hashlib,json,random,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX,UC_X86_REG_RBX,UC_X86_REG_RDI,UC_X86_REG_R14,UC_X86_REG_R15,UC_X86_REG_RSP,UC_X86_REG_RIP
from sranipal_linux.lip_camera import source_lip_metadata

EXPECTED='9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77'
def verify(path):
    raw=Path(path).read_bytes();digest=hashlib.sha256(raw).hexdigest()
    if digest!=EXPECTED:raise ValueError('Unexpected camera DLL')
    pe=pefile.PE(data=raw);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
    memory=0x20000000;stub=0x30000000;uc.mem_map(memory,0x10000);uc.mem_map(stub,0x1000)
    uc.reg_write(UC_X86_REG_RBX,memory)
    uc.mem_write(memory+0x84,b'\xff'*8)
    uc.emu_start(base+0x2756,base+0x275f,count=10)
    if bytes(uc.mem_read(memory+0x84,8))!=bytes(8):raise AssertionError('Constructor metadata is not zero')
    uc.mem_write(memory+0x1010,struct.pack('<Q',memory));uc.mem_write(base+0x82b0,struct.pack('<Q',stub))
    ticks=[0]
    def hook(machine,address,size,user):
        if address!=stub:return
        machine.reg_write(UC_X86_REG_RAX,ticks[0]&0xffffffff)
        sp=machine.reg_read(UC_X86_REG_RSP);machine.reg_write(UC_X86_REG_RIP,struct.unpack('<Q',machine.mem_read(sp,8))[0]);machine.reg_write(UC_X86_REG_RSP,sp+8)
    uc.hook_add(UC_HOOK_CODE,hook);rng=random.Random(0x38c4)
    cases=[(0,0),(0x7fffffff,0x7fffffff),(0xffffffff,-1)]+[(rng.randrange(2**32),rng.randrange(-2**31,2**31)) for _ in range(1000)]
    for previous,clock in cases:
        ticks[0]=clock;uc.mem_write(memory+0x84,struct.pack('<I',previous))
        for reg,value in ((UC_X86_REG_RDI,memory+0x1000),(UC_X86_REG_R14,memory+0x2000),(UC_X86_REG_R15,memory+0x2004),(UC_X86_REG_RSP,memory+0x8000)):
            uc.reg_write(reg,value)
        uc.emu_start(base+0x38c4,base+0x38f8,count=100)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x38f8:raise AssertionError('Unexpected metadata control flow')
        actual=struct.unpack('<ii',uc.mem_read(memory+0x2000,8))
        if actual!=source_lip_metadata(previous,clock):raise AssertionError('Metadata mismatch')
    return {'sha256':digest,'cases':len(cases),'constructor_zero_verified':True,'source_range':'0x1800038c4..0x1800038f8','scope':'Original metadata stores and mocked CRT clock; real Windows clock epoch and hardware unverified','hardware_accessed':False}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    a=p.parse_args();r=verify(a.dll);Path(a.output).write_text(json.dumps(r,indent=2)+'\n');print(json.dumps(r,indent=2))
