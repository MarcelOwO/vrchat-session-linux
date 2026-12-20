#!/usr/bin/env python3
"""Verify openness/wide mapping and bilateral coupling against source."""
import argparse
import json
from pathlib import Path
import random
import struct
import numpy as np
from eye_oracle import EyeOracle, EXPECTED_SHA256
from sranipal_linux.eye_postprocess import map_openness_wide, couple_wide_eyes

def verify(dll):
    oracle=EyeOracle(dll)
    initial=oracle.state()
    rng=random.Random(0x12ea0)
    mapping=0
    for eye in (0,1):
        for sample in range(500):
            memory=bytearray(initial)
            v=np.frombuffer(memory,dtype='<f4')
            v[0x38//4+eye]=.1
            v[0x80//4+eye]=.7
            v[0x48//4+eye]=.9
            current=(.1,.7,0,1)[sample] if sample<4 else rng.uniform(0,2)
            raw=rng.uniform(0,4)
            offset=0xc8+eye*0x20
            oracle.uc.mem_write(oracle.STATE,bytes(memory))
            expected=map_openness_wide(memory,offset,current,raw,eye)
            oracle.uc.mem_write(oracle.OUTPUT,struct.pack('<3f',current,0,raw))
            oracle.uc.reg_write(oracle.reg.UC_X86_REG_RDX,oracle.STATE+offset)
            oracle.uc.reg_write(oracle.reg.UC_X86_REG_R8,oracle.OUTPUT)
            oracle.uc.reg_write(oracle.reg.UC_X86_REG_R9,oracle.OUTPUT+4)
            oracle._invoke(0x12ea0,rcx=oracle.STATE,stack_args=(oracle.OUTPUT+8,eye))
            if bytes(memory)!=oracle.state() or struct.pack('<2f',*expected)!=bytes(oracle.uc.mem_read(oracle.OUTPUT,8)):
                raise AssertionError(f'Wide mapping mismatch {eye,sample}')
            mapping+=1
    for sample in range(1000):
        memory=bytearray(initial)
        v=np.frombuffer(memory,dtype='<f4')
        v[0x80//4:0x88//4]=(.7,.7)
        output=[rng.uniform(0,1) for _ in range(30)]
        if sample%4!=0:
            output[2:4]=[1,1]
        if sample%4==1: output[4:6]=[.8,.2]
        elif sample%4==2: output[4:6]=[.2,.8]
        elif sample%4==3: output[4:6]=[.5,.5]
        oracle.uc.mem_write(oracle.STATE,bytes(memory))
        oracle.uc.mem_write(oracle.OUTPUT,struct.pack('<30f',*output))
        couple_wide_eyes(memory,output)
        oracle.uc.reg_write(oracle.reg.UC_X86_REG_RDX,oracle.OUTPUT)
        oracle._invoke(0x13030,rcx=oracle.STATE)
        if bytes(memory)!=oracle.state() or struct.pack('<30f',*output)!=bytes(oracle.uc.mem_read(oracle.OUTPUT,120)):
            raise AssertionError(f'Wide coupling mismatch {sample}')
    return {'source_sha256':EXPECTED_SHA256,'mapping_cases':mapping,'coupling_cases':1000,
            'method':'Independent mapping/coupling translations versus original isolated instructions',
            'all_state_and_output_bytes_bit_exact':True,'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.dll)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
