#!/usr/bin/env python3
"""Substitute translated helpers into the isolated original eye main routine.

Remaining instructions are an oracle only, never a proposed Linux runtime.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import random
import struct

from eye_oracle import EyeOracle, EXPECTED_SHA256
from sranipal_linux.eye_postprocess import (
    presence, reset_after_absence, update_peak_baseline, update_peaks,
    update_invalid_origin_baseline, map_openness_wide, couple_wide_eyes,
    reset_expression_eye, update_frown_baseline)

def install_helpers(oracle):
    from unicorn import UC_HOOK_CODE
    counts=Counter()
    def replace(uc,address,size,_):
        r=oracle.reg
        state=uc.reg_read(r.UC_X86_REG_RCX)
        output=uc.reg_read(r.UC_X86_REG_RDX)
        arg3=uc.reg_read(r.UC_X86_REG_R8)
        rsp=uc.reg_read(r.UC_X86_REG_RSP)
        memory=bytearray(uc.mem_read(state,0x360))
        def stack_float(index):
            return struct.unpack('<f',uc.mem_read(rsp+0x28+8*index,4))[0]
        def xmm3():
            return struct.unpack('<f',struct.pack('<I',uc.reg_read(r.UC_X86_REG_XMM3)&0xffffffff))[0]
        rva=address-oracle.base
        if rva==0x111e0:
            def xmm(index):
                return struct.unpack('<f',struct.pack('<I',uc.reg_read(getattr(r,'UC_X86_REG_XMM'+str(index)))&0xffffffff))[0]
            left=bool(uc.mem_read(rsp+0x40,1)[0])
            reset_expression_eye(memory,xmm(1),xmm(2),xmm(3),
                                 stack_float(0),stack_float(1),stack_float(2),left)
        elif rva==0x12430:
            left=bool(uc.mem_read(rsp+0x30,1)[0])
            right=bool(uc.mem_read(rsp+0x38,1)[0])
            values=presence(memory,xmm3(),stack_float(0),left,right)
            uc.mem_write(output,struct.pack('<f',values[0]))
            uc.mem_write(arg3,struct.pack('<f',values[1]))
        elif rva==0x126d0:
            values=reset_after_absence(memory,xmm3(),*(stack_float(i) for i in range(3)))
            uc.mem_write(output,struct.pack('<f',values[0]))
            uc.mem_write(arg3,struct.pack('<f',values[1]))
        elif rva==0x12ea0:
            wide_ptr=uc.reg_read(r.UC_X86_REG_R9)
            raw_ptr=struct.unpack('<Q',uc.mem_read(rsp+0x28,8))[0]
            eye=struct.unpack('<i',uc.mem_read(rsp+0x30,4))[0]
            if raw_ptr in (arg3,wide_ptr):
                raise AssertionError('Unmodeled source/output alias in wide mapping')
            openness=struct.unpack('<f',uc.mem_read(arg3,4))[0]
            raw=struct.unpack('<f',uc.mem_read(raw_ptr,4))[0]
            values=map_openness_wide(memory,output-state,openness,raw,eye)
            uc.mem_write(arg3,struct.pack('<f',values[0]))
            uc.mem_write(wide_ptr,struct.pack('<f',values[1]))
        else:
            values=struct.unpack('<30f',uc.mem_read(output,120))
            if rva==0x128a0: update_peak_baseline(memory,values,arg3)
            elif rva==0x12a20: update_peaks(memory,values,arg3)
            elif rva==0x12b70:
                eye=struct.unpack('<i',uc.mem_read(rsp+0x28,4))[0]
                update_invalid_origin_baseline(memory,values,arg3,xmm3(),eye)
            elif rva==0x10ee0:
                eye=struct.unpack('<i',uc.mem_read(rsp+0x28,4))[0]
                update_frown_baseline(memory,values,arg3,xmm3(),eye)
            elif rva==0x13030:
                values=list(values)
                couple_wide_eyes(memory,values)
                uc.mem_write(output,struct.pack('<30f',*values))
            else: raise AssertionError('Unexpected replacement address')
        uc.mem_write(state,bytes(memory))
        target=struct.unpack('<Q',uc.mem_read(rsp,8))[0]
        uc.reg_write(r.UC_X86_REG_RSP,rsp+8)
        uc.reg_write(r.UC_X86_REG_RIP,target)
        counts[hex(rva)]+=1
    for rva in (0x10ee0,0x111e0,0x12430,0x126d0,0x128a0,0x12a20,0x12b70,0x12ea0,0x13030):
        oracle.uc.hook_add(UC_HOOK_CODE,replace,begin=oracle.base+rva,end=oracle.base+rva)
    return counts

def verify(dll):
    rng=random.Random(1311)
    original=EyeOracle(dll)
    hybrid=EyeOracle(dll)
    counts=install_helpers(hybrid)
    for frame in range(1200):
        # Long present/absent runs cross warmup and sustained absence gates.
        raw=[0]*5 if frame%600>=400 else [rng.uniform(.2,1) for _ in range(5)]
        flags={'left_origin_valid':frame%600<100,
               'right_origin_valid':100<=frame%600<200}
        a=original.step(raw,**flags)
        b=hybrid.step(raw,**flags)
        if struct.pack('<30f',*a)!=struct.pack('<30f',*b) or original.state()!=hybrid.state():
            raise AssertionError(f'Integrated helper mismatch on frame {frame}')
    if any(not counts[hex(rva)] for rva in (0x10ee0,0x111e0,0x12430,0x126d0,0x128a0,0x12a20,0x12b70,0x12ea0,0x13030)):
        raise AssertionError('A translated helper was never exercised')
    return {'source_sha256':EXPECTED_SHA256,
            'method':'Original main routine versus same routine with nine independent Python helpers substituted',
            'frames':1200,'translated_helper_calls':dict(counts),
            'all_30_output_floats_bit_exact':True,'all_864_state_bytes_bit_exact':True,
            'complete_independent_eye_runtime':False,'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.dll)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
