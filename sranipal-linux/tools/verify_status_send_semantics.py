#!/usr/bin/env python3
"""Inspect the original status-send instruction range without device access."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
from unicorn.x86_const import (UC_X86_REG_RSP, UC_X86_REG_RBP, UC_X86_REG_RBX,
    UC_X86_REG_RDI, UC_X86_REG_R15, UC_X86_REG_RAX, UC_X86_REG_RIP,
    UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8)

HASHES=('d570fad4aadefc83a4c6202df417864ecb2a6105d193ed653dc4b9d9abfe1be0',
        'f8b0207f5c0e368d2be2e496ede960ac55c2e4b09c9ab15082c91e1ea8b1b31f')

def verify(paths):
    images=[]
    for path,expected in zip(paths,HASHES):
        data=Path(path).read_bytes()
        if hashlib.sha256(data).hexdigest()!=expected:raise ValueError('Unexpected USB DLL')
        images.append(pefile.PE(data=data))
    if images[0].get_data(0x219a,0x31)!=images[1].get_data(0x219a,0x31):
        raise AssertionError('Status-send instruction ranges differ')
    cases=[]
    for valid in (False,True):
        for feature_result in (0,1):
            pe=images[0];base=pe.OPTIONAL_HEADER.ImageBase
            uc=Uc(UC_ARCH_X86,UC_MODE_64)
            uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
            uc.mem_write(base,pe.get_memory_mapped_image())
            stack,heap,hook_address=0x20000000,0x30000000,0x40000000
            for address in (stack,heap,hook_address):uc.mem_map(address,0x10000)
            uc.mem_write(base+0x9010,struct.pack('<Q',hook_address))
            bp=stack+0x5000;sp=stack+0x8000
            handle=0x1234 if valid else 0xffffffffffffffff
            uc.mem_write(bp+0x168,struct.pack('<Q',handle))
            for register,value in ((UC_X86_REG_RSP,sp),(UC_X86_REG_RBP,bp),
                    (UC_X86_REG_RBX,heap+0x100),(UC_X86_REG_RDI,heap),
                    (UC_X86_REG_R15,0)):uc.reg_write(register,value)
            calls=[]
            def hook(machine,address,size,user):
                if address not in (hook_address,base+0x6d84):return
                if address==hook_address:
                    calls.append(tuple(machine.reg_read(r) for r in (UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8)))
                    machine.reg_write(UC_X86_REG_RAX,feature_result)
                s=machine.reg_read(UC_X86_REG_RSP)
                machine.reg_write(UC_X86_REG_RIP,struct.unpack('<Q',machine.mem_read(s,8))[0])
                machine.reg_write(UC_X86_REG_RSP,s+8)
            uc.hook_add(UC_HOOK_CODE,hook)
            uc.emu_start(base+0x219a,base+0x1fed,count=100)
            if uc.reg_read(UC_X86_REG_RIP)!=base+0x1fed:raise AssertionError('Unexpected control flow')
            if calls!=([(handle,heap,64)] if valid else []):raise AssertionError('Unexpected feature call')
            if uc.reg_read(UC_X86_REG_R15)!=0:raise AssertionError('Return state changed')
            cases.append({'valid_handle':valid,'feature_return':feature_result,'feature_called':bool(calls),'return_register':0})
    return {'sha256':list(HASHES),'cases':cases,'range':'0x18000219a..0x1800021c6',
            'assumptions':'Entered sender with r15=0; later cleanup and full enumeration not emulated',
            'hardware_accessed':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',required=True);p.add_argument('--device',required=True);p.add_argument('--output',required=True)
    args=p.parse_args();result=verify((args.root,args.device))
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
