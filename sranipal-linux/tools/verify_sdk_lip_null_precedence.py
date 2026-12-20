#!/usr/bin/env python3
"""Check the original lip getter's early return behavior, without a loader."""
import argparse
import hashlib
import json
import struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
from unicorn.x86_const import UC_X86_REG_RAX,UC_X86_REG_RCX,UC_X86_REG_RIP,UC_X86_REG_RSP

HASHES={'58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e',
        'ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7'}

def check_output_requests(uc, base, entry, stack):
    from unicorn.x86_const import UC_X86_REG_R8, UC_X86_REG_RDX, UC_X86_REG_RSI
    data, descriptors = stack + 0x1000, stack + 0x2000
    for image in (0, stack + 0x3000):
        expected = [(2, data), (3, data + 4), (0, data + 16)]
        if image:
            expected.append((1, image))
        uc.mem_write(data+8, struct.pack('<Q',image))
        uc.mem_write(descriptors, bytes(96))
        uc.reg_write(UC_X86_REG_RSI, data)
        uc.reg_write(UC_X86_REG_RCX, data)
        uc.reg_write(UC_X86_REG_RSP, stack+0x8000)
        uc.emu_start(base+entry+0x38, base+entry+0x70, count=32)
        if uc.reg_read(UC_X86_REG_RCX) != len(expected)*24:
            raise AssertionError('Wrong output descriptor allocation size')
        # Supply the descriptor allocation and stop before the runtime call.
        uc.reg_write(UC_X86_REG_RAX, descriptors)
        uc.emu_start(base+entry+0x75, base+entry+0xca, count=64)
        if (uc.reg_read(UC_X86_REG_RIP) != base+entry+0xca
                or uc.reg_read(UC_X86_REG_R8) != len(expected)
                or uc.reg_read(UC_X86_REG_RDX) != descriptors):
            raise AssertionError('Invalid module getter call')
        for index, (field, pointer) in enumerate(expected):
            record = uc.mem_read(descriptors+24*index,24)
            if struct.unpack_from('<H',record,2)[0] != field or struct.unpack_from('<Q',record,16)[0] != pointer:
                raise AssertionError('Unexpected facial output field or buffer')


def verify(paths):
    cases=[];hashes=[]
    for path in paths:
        raw=Path(path).read_bytes();digest=hashlib.sha256(raw).hexdigest()
        if digest not in HASHES:raise ValueError('Unexpected SRanipal SDK')
        hashes.append(digest);pe=pefile.PE(data=raw);base=pe.OPTIONAL_HEADER.ImageBase
        for name,entry,flag in (('GetLipData',0x8f40,0x16a21),('GetLipData_v2',0x9040,0x16a23)):
            for runtime in (0,1):
                for module in (0,1):
                    uc=Uc(UC_ARCH_X86,UC_MODE_64)
                    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
                    stack,stop=0x20000000,0x30000000
                    uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
                    uc.mem_write(stack+0x8000,struct.pack('<Q',stop));uc.reg_write(UC_X86_REG_RSP,stack+0x8000)
                    uc.reg_write(UC_X86_REG_RCX,0)
                    uc.mem_write(base+0x16a01,bytes((runtime,)));uc.mem_write(base+flag,bytes((module,)))
                    uc.emu_start(base+entry,stop,count=60)
                    actual=uc.reg_read(UC_X86_REG_RAX)&0xffffffff
                    expected=1004 if runtime and module else 0xfffffffe
                    if uc.reg_read(UC_X86_REG_RIP)!=stop or actual!=expected:raise AssertionError((name,runtime,module,actual))
                    cases.append({'version':digest,'function':name,'runtime':runtime,'module':module,'result':-2 if expected==0xfffffffe else expected})
            check_output_requests(uc,base,entry,stack)
    return {'output_request_cases':4*len(hashes),'sha256':hashes,'cases':cases,'method':'Emulated getter early returns and output descriptor construction with and without an image pointer',
            'limitations':'No runtime initialization, allocation, predictor call or camera access'}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',nargs='+');p.add_argument('--output',required=True)
    a=p.parse_args();result=verify(a.dll);Path(a.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
