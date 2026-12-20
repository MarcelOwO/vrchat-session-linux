#!/usr/bin/env python3
"""Compare status feature reports with isolated original assembly blocks."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RAX,UC_X86_REG_R13,UC_X86_REG_R15,UC_X86_REG_RIP
from sranipal_linux.eye_hid import build_tracking_status

HASHES={'root':'d570fad4aadefc83a4c6202df417864ecb2a6105d193ed653dc4b9d9abfe1be0',
        'device':'f8b0207f5c0e368d2be2e496ede960ac55c2e4b09c9ab15082c91e1ea8b1b31f'}

def verify(root,device):
    sections=[]
    for label,path in (('root',root),('device',device)):
        blob=Path(path).read_bytes()
        if hashlib.sha256(blob).hexdigest()!=HASHES[label]:raise ValueError('Unexpected '+label+' USB DLL')
        pe=pefile.PE(data=blob);sections.append(pe.get_data(0x1f91,0x216f-0x1f91))
        if label=='root':reference=pe
    if sections[0]!=sections[1]:raise AssertionError('Report assembly differs between DLLs')
    base=reference.OPTIONAL_HEADER.ImageBase;uc=Uc(UC_ARCH_X86,UC_MODE_64)
    uc.mem_map(base,(reference.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,reference.get_memory_mapped_image())
    stack,heap=0x20000000,0x30000000
    uc.mem_map(stack,0x10000);uc.mem_map(heap,0x1000)
    def hook(uc,address,size,_):
        if address!=base+0x6dd0:return
        sp=uc.reg_read(UC_X86_REG_RSP);target=struct.unpack('<Q',uc.mem_read(sp,8))[0]
        uc.reg_write(UC_X86_REG_RAX,heap);uc.reg_write(UC_X86_REG_RSP,sp+8);uc.reg_write(UC_X86_REG_RIP,target)
    uc.hook_add(UC_HOOK_CODE,hook)
    rng=random.Random(0x2978);cases=0
    for value in range(256):
        for _ in range(2):
            sp=stack+0x8000;uc.mem_write(sp,rng.randbytes(0x100));uc.mem_write(heap,rng.randbytes(64))
            uc.reg_write(UC_X86_REG_RSP,sp);uc.reg_write(UC_X86_REG_R13,value);uc.reg_write(UC_X86_REG_R15,0)
            uc.emu_start(base+0x1f91,base+0x216f,count=1000)
            if uc.reg_read(UC_X86_REG_RIP)!=base+0x216f:raise RuntimeError('Report assembly did not finish')
            if bytes(uc.mem_read(heap,64))!=build_tracking_status(value):raise AssertionError(f'Status report mismatch: {value}')
            cases+=1
    return {'dll_sha256':HASHES,'report_assembly_identical_between_dlls':True,'cases':cases,
            'source_range':['0x180001f91','0x18000216f'],'rea_evidence_id':'ev_6da2ed7a231d1311d056ee23562d805b75a47351b1e3cc360461bec5519e94aa',
            'method':'isolated original report assembly, private allocation hook, all byte inputs and stack canaries',
            'device_discovery_send_return_and_device_effects_verified':False,'hardware_accessed':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--root',required=True);p.add_argument('--device',required=True);p.add_argument('--output',required=True)
    a=p.parse_args();result=verify(a.root,a.device);Path(a.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
