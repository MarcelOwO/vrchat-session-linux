#!/usr/bin/env python3
"""Check original SDK callback-list selection using isolated instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RIP

SHA='58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e'
def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=SHA:raise ValueError('Unexpected SDK DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    targets={base+0x858c:'v1',base+0x871c:'v2',base+0x88fa:'none'}
    def stop(machine,address,size,user):
        if address in targets:machine.emu_stop()
    uc.hook_add(UC_HOOK_CODE,stop)
    cases=0
    for v1 in range(81):
        for v2 in range(81):
            for start,end,count in ((0x16a40,0x16a48,v1),(0x16a28,0x16a30,v2)):
                uc.mem_write(base+start,struct.pack('<Q',0x30000000))
                uc.mem_write(base+end,struct.pack('<Q',0x30000000+count*8))
            uc.emu_start(base+0x8574,base+0x9000,count=30)
            actual=targets.get(uc.reg_read(UC_X86_REG_RIP))
            expected='v1' if v1 else 'v2' if v2 else 'none'
            if actual!=expected:raise AssertionError((v1,v2,actual,expected))
            cases+=1
    camera_cases = 0
    for start, end, frame, size in ((0x8628, 0x8688, 0x16c60, 216),
                                     (0x87bf, 0x8883, 0x16dd0, 240)):
        for left in range(256):
            for right in (0, 1, 254, 255):
                expected = bytearray([0x5a] * size)
                expected[16], expected[64] = left, right
                uc.mem_write(base + frame, bytes(expected))
                uc.mem_write(base + 0x16a02, bytes(1))
                uc.emu_start(base + start, base + end, count=20)
                expected[0] = (left | right) & 1
                if uc.reg_read(UC_X86_REG_RIP) != base + end or uc.mem_read(base + frame, size) != expected:
                    raise AssertionError((start, left, right))
                camera_cases += 1
    return {'sha256':SHA,'cases':cases,'method':'isolated original selector branches over callback-list sizes 0..80',
            'camera_only_projection_cases':camera_cases,
            'camera_only_ranges':['0x180008628..0x180008688','0x1800087bf..0x180008883'],
            'ranges':['0x180008574..0x18000858c','0x180008704..0x18000871c'],
            'limitations':'Does not execute callback delivery, locks, event scheduling or device runtime',
            'hardware_accessed':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    a=p.parse_args();r=verify(a.dll);Path(a.output).write_text(json.dumps(r,indent=2)+'\n');print(json.dumps(r,indent=2))
