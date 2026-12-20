#!/usr/bin/env python3
"""Compare eye-status history with isolated original instruction ranges."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import numpy as np
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_XMM1,UC_X86_REG_XMM2,UC_X86_REG_RIP
from sranipal_linux.eye_status import EyeStatusHistory

EXPECTED='3cb2946f09410441543b96e0d0c60cef413279d2781d8406d931c6bf06ff6d82'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected eye prediction DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    state,stack=0x20000000,0x30000000
    uc.mem_map(state,0x1000);uc.mem_map(stack,0x10000)
    rng=random.Random(0xe6e0);count=0
    low=np.float32(.4);high=np.float32(.6)
    edges=[0.,float(np.nextafter(low,np.float32(0))),float(low),float(np.nextafter(low,np.float32(1))),
           float(np.nextafter(high,np.float32(0))),float(high),float(np.nextafter(high,np.float32(1))),1.]
    for index in range(16):
        for case in range(100):
            first=[rng.choice((-1,0,1)) for _ in range(16)];second=[rng.choice((-1,0,1)) for _ in range(16)]
            left=edges[case] if case<len(edges) else rng.random()
            right=edges[-1-case] if case<len(edges) else rng.random()
            history=EyeStatusHistory(first,second,index=index);history.record(left,right)
            initial=bytearray(rng.randbytes(0x1c0))
            struct.pack_into('<16i',initial,0xa4,*first);struct.pack_into('<16i',initial,0x11c,*second)
            uc.mem_write(state,bytes(initial));uc.mem_write(base+0x1b96c,struct.pack('<i',index))
            sp=stack+0xff00;uc.reg_write(UC_X86_REG_RSP,sp);uc.reg_write(UC_X86_REG_RCX,state)
            uc.reg_write(UC_X86_REG_XMM1,struct.unpack('<I',struct.pack('<f',left))[0])
            uc.reg_write(UC_X86_REG_XMM2,struct.unpack('<I',struct.pack('<f',right))[0])
            uc.emu_start(base+0xe6e0,base+0xe7f6,count=200)
            if uc.reg_read(UC_X86_REG_RIP)!=base+0xe7f6:raise RuntimeError('History recording did not finish')
            actual_index=struct.unpack('<i',uc.mem_read(base+0x1b96c,4))[0]
            observed=(struct.unpack('<16i',uc.mem_read(state+0xa4,64)),struct.unpack('<16i',uc.mem_read(state+0x11c,64)))
            if (actual_index,observed)!=(history.index,history.histories):raise AssertionError(f'History mismatch {index=} {case=}')
            uc.reg_write(UC_X86_REG_RSP,sp);uc.reg_write(UC_X86_REG_RCX,state);uc.reg_write(UC_X86_REG_RDX,actual_index)
            uc.emu_start(base+0xe8b0,base+0xec03,count=10000)
            if uc.reg_read(UC_X86_REG_RIP)!=base+0xec03:raise RuntimeError('Status evaluation did not finish')
            actual=uc.mem_read(state+0xa0,1)[0]
            if actual!=history.evaluate():raise AssertionError(f'Status mismatch {index=} {case=}')
            count+=1
    return {'dll_sha256':EXPECTED,'cases':count,'all_initial_indices':16,'source_threshold_neighbors_included':True,
            'rea_evidence_ids':['ev_6a8731d18b57e32835ae6b89d7cb6190c600dc6187a6509c9e5cd31f1e38191a',
                                'ev_b006cb35cf6fedf382dac44b09c600ba95f1925e46f684c07be36ee2adab6b2a'],
            'method':'isolated history-update and classification instruction ranges; no time or HID calls',
            'original_initialization_and_timing_verified':False,'hardware_verified':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.dll);Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
