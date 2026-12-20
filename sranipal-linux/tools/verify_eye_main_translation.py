#!/usr/bin/env python3
"""Check translated main processing with frown instructions as a test oracle.

This hybrid is verification only. Production still needs an independent frown
translation, camera capture and calibrated gaze estimation.
"""
import argparse
import json
from pathlib import Path
import random
import struct
from eye_oracle import EyeOracle, EXPECTED_SHA256
from sranipal_linux.eye_postprocess import process_before_frown, initialize_eye_state

def verify(dll):
    original=EyeOracle(dll)
    hybrid=EyeOracle(dll)
    memory=initialize_eye_state()
    if bytes(memory)!=hybrid.state():
        raise AssertionError('Independent initial state differs')
    rng=random.Random(1311)
    canary_rng=random.Random(10200)
    initializer=EyeOracle(dll)
    for index in range(100):
        canary=bytearray(canary_rng.randbytes(0x360))
        initializer.uc.mem_write(initializer.STATE,bytes(canary))
        initializer._invoke(0x10200,rcx=initializer.STATE)
        initialize_eye_state(canary)
        if bytes(canary)!=initializer.state():
            raise AssertionError(f'Initializer write boundaries differ in case {index}')
    frown_calls=0
    for frame in range(1600):
        raw=[0]*5 if frame%600>=400 else [rng.uniform(.01,1) for _ in range(5)]
        left=frame%600<100
        right=100<=frame%600<200
        reference=original.step(raw,left_origin_valid=left,right_origin_valid=right)
        output,ready=process_before_frown(memory,raw,left,right)
        if ready:
            if hybrid.allocations:
                raise AssertionError('Unexpected retained frown allocations')
            hybrid.cursor=0
            source=hybrid._allocate(20)
            hybrid.uc.mem_write(source,struct.pack('<5f',*raw))
            hybrid.uc.mem_write(hybrid.VECTOR,struct.pack('<3Q',source,source+20,source+20))
            hybrid.uc.mem_write(hybrid.STATE,bytes(memory))
            hybrid.uc.mem_write(hybrid.OUTPUT,output.tobytes())
            r=hybrid.reg
            hybrid.uc.reg_write(r.UC_X86_REG_RDX,hybrid.OUTPUT)
            hybrid.uc.reg_write(r.UC_X86_REG_R8,hybrid.VECTOR)
            hybrid.uc.reg_write(r.UC_X86_REG_R9,int(left))
            hybrid._invoke(0x11390,rcx=hybrid.STATE,stack_args=(int(right),))
            memory[:]=hybrid.state()
            actual=bytes(hybrid.uc.mem_read(hybrid.OUTPUT,120))
            if hybrid.allocations:
                raise AssertionError('Frown did not release temporary allocations')
            frown_calls+=1
        else:
            actual=output.tobytes()
        if actual!=struct.pack('<30f',*reference) or bytes(memory)!=original.state():
            raise AssertionError(f'Translated main + reference frown differs at frame {frame}')
    return {'source_sha256':EXPECTED_SHA256,'frames':1600,'reference_frown_calls':frown_calls,
            'method':'Independent main/prefrown translation plus original frown oracle versus complete original routine',
            'all_30_outputs_and_864_state_bytes_bit_exact':True,
            'independent_frown_implemented':False,'independent_initializer_implemented':True,
            'initializer_whole_state_cases':101,
            'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.dll)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
