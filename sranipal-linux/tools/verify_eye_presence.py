#!/usr/bin/env python3
"""Check the independent eye-presence helper against original instructions."""
import argparse
import json
import random
import struct
from pathlib import Path

import numpy as np
from eye_oracle import EyeOracle, EXPECTED_SHA256
from sranipal_linux.eye_postprocess import presence, reset_after_absence, update_peak_baseline, reset_expression_eye

def verify(dll):
    oracle=EyeOracle(dll)
    rng=random.Random(12430)
    threshold=np.float32(.05)
    raw_values=[0,.05,float(np.nextafter(threshold,np.float32(0))),
                float(np.nextafter(threshold,np.float32(1))),1]
    cases=0
    resets=0
    for left,right in ((False,False),(True,False),(False,True),(True,True)):
        for index in range(250):
            raw=raw_values[index] if index<len(raw_values) else rng.uniform(0,.1)
            # Whole-state canaries expose unintended writes and missing resets.
            memory=bytearray(rng.randbytes(0x360))
            oracle.uc.mem_write(oracle.STATE,bytes(memory))
            oracle.uc.mem_write(oracle.OUTPUT,bytes([0x5a])*8)
            expected=presence(memory,raw,threshold,left,right)
            oracle.uc.reg_write(oracle.reg.UC_X86_REG_RDX,oracle.OUTPUT)
            oracle.uc.reg_write(oracle.reg.UC_X86_REG_R8,oracle.OUTPUT+4)
            bits=struct.unpack('<I',struct.pack('<f',threshold))[0]
            oracle._invoke(0x12430,rcx=oracle.STATE,xmm=(0,0,raw),
                           stack_args=(bits,int(left),int(right)))
            if bytes(memory)!=oracle.state():
                raise AssertionError(f'Presence state differs in case {cases}')
            if struct.pack('<2f',*expected)!=bytes(oracle.uc.mem_read(oracle.OUTPUT,8)):
                raise AssertionError(f'Presence output differs in case {cases}')
            cases+=1
            resets+=int(expected[0]==0)
    for index in range(1000):
        memory=bytearray(rng.randbytes(0x360))
        oracle.uc.mem_write(oracle.STATE,bytes(memory))
        args=(.5,.8,.5,0) if index==0 else tuple(rng.uniform(-1,1) for _ in range(4))
        expected=reset_after_absence(memory,*args)
        oracle.uc.reg_write(oracle.reg.UC_X86_REG_RDX,oracle.OUTPUT)
        oracle.uc.reg_write(oracle.reg.UC_X86_REG_R8,oracle.OUTPUT+4)
        stack=tuple(struct.unpack('<I',struct.pack('<f',x))[0] for x in args[1:])
        oracle._invoke(0x126d0,rcx=oracle.STATE,xmm=(0,0,args[0]),stack_args=stack)
        if bytes(memory)!=oracle.state():
            raise AssertionError(f'Sustained absence state differs in case {index}')
        if struct.pack('<2f',*expected)!=bytes(oracle.uc.mem_read(oracle.OUTPUT,8)):
            raise AssertionError(f'Sustained absence outputs differ in case {index}')
    baseline_cases=0
    for eye in (0,1):
        memory=bytearray(rng.randbytes(0x360))
        v=np.frombuffer(memory,dtype='<f4')
        for offset,value in ((0x290,1),(0x2c0,.001),(0x2b0,.05),(0x270,.7)):
            v[offset//4+eye]=value
        oracle.uc.mem_write(oracle.STATE,bytes(memory))
        for index in range(1000):
            output=[rng.uniform(0,1) for _ in range(4)]
            update_peak_baseline(memory,output,eye)
            oracle.uc.mem_write(oracle.OUTPUT,struct.pack('<4f',*output))
            oracle.uc.reg_write(oracle.reg.UC_X86_REG_RDX,oracle.OUTPUT)
            oracle.uc.reg_write(oracle.reg.UC_X86_REG_R8,eye)
            oracle._invoke(0x128a0,rcx=oracle.STATE)
            if bytes(memory)!=oracle.state():
                raise AssertionError(f'Peak baseline state differs at eye {eye}, frame {index}')
            baseline_cases+=1
    for left in (False,True):
        for index in range(250):
            memory=bytearray(rng.randbytes(0x360))
            oracle.uc.mem_write(oracle.STATE,bytes(memory))
            args=tuple(rng.uniform(.001,10) for _ in range(6))
            reset_expression_eye(memory,*args,left)
            stack=tuple(struct.unpack('<I',struct.pack('<f',x))[0] for x in args[3:])+(int(left),)
            oracle._invoke(0x111e0,rcx=oracle.STATE,xmm=args[:3],stack_args=stack)
            if bytes(memory)!=oracle.state():
                raise AssertionError(f'Expression eye reset differs at {left,index}')
    return {'source_sha256':EXPECTED_SHA256,
            'method':'Independent presence/reset translation versus isolated original instructions',
            'cases':cases,'absence_resets':resets,'origin_flag_combinations':4,
            'sustained_absence_reset_cases':1000,
            'adaptive_peak_baseline_updates':baseline_cases,
            'per_eye_expression_reset_cases':500,
            'threshold_neighbors_tested':True,'entire_0x360_byte_state_bit_exact':True,
            'both_output_floats_bit_exact':True,'hardware_verified':False,
            'complete_eye_postprocessor_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.dll)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
