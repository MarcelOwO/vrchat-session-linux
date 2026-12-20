#!/usr/bin/env python3
"""Verify the translated beginning of the original eye main routine."""
import argparse
import json
from pathlib import Path
import random
import struct
from eye_oracle import EyeOracle, EXPECTED_SHA256
from sranipal_linux.eye_postprocess import begin_eye_frame, process_before_frown

def verify(dll,stage='gate'):
    from unicorn import UC_HOOK_CODE
    oracle=EyeOracle(dll)
    memory=bytearray(oracle.state())
    rng=random.Random(0xf8ca)
    stopped=[]
    def stop(uc,address,size,_):
        stopped.append(address-oracle.base)
        uc.reg_write(oracle.reg.UC_X86_REG_RIP,oracle.TRAPS)
        uc.emu_stop()
    endpoint=0xfb0d if stage=='gate' else 0x10169
    for rva in (endpoint,0x101d0):
        oracle.uc.hook_add(UC_HOOK_CODE,stop,begin=oracle.base+rva,end=oracle.base+rva)
    ready_count=0
    for frame in range(2000):
        raw=0 if frame%300>=200 else rng.uniform(.06,1)
        left=frame%600<100
        right=100<=frame%600<200
        raw_values=[raw]+[rng.uniform(0,1) for _ in range(4)]
        if stage=='gate':
            output,ready=begin_eye_frame(memory,raw,left,right)
        else:
            output,ready=process_before_frown(memory,raw_values,left,right)
        source=oracle.OUTPUT+0x100
        oracle.uc.mem_write(source,struct.pack('<5f',*raw_values))
        oracle.uc.mem_write(oracle.VECTOR,struct.pack('<3Q',source,source+20,source+20))
        oracle.uc.mem_write(oracle.OUTPUT,bytes(120))
        stopped.clear()
        oracle._invoke(0xf8a0,rcx=oracle.OBJECT,xmm=(.2,.5,.5),
                       stack_args=(oracle.OUTPUT,oracle.VECTOR,int(left),int(right)))
        original_ready=stopped==[endpoint]
        if not stopped or ready!=original_ready:
            raise AssertionError(f'Frame gate decision differs at {frame}')
        if bytes(memory)!=oracle.state() or output.tobytes()!=bytes(oracle.uc.mem_read(oracle.OUTPUT,120)):
            differences=[hex(i) for i,(a,b) in enumerate(zip(memory,oracle.state())) if a!=b]
            raise AssertionError(f'{stage} state/output differs at {frame}; state offsets {differences[:16]}')
        if oracle.allocations:
            raise AssertionError('Unexpected retained temporary allocations at stage boundary')
        ready_count+=int(ready)
    return {'source_sha256':EXPECTED_SHA256,
            'method':f'Translated main {stage} stage versus original prefix, stopped at {hex(endpoint)} or early exit',
            'frames':2000,'ready_frames':ready_count,'all_output_and_state_bytes_bit_exact':True,
            'complete_eye_postprocessor_verified':False,'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--stage',choices=('gate','prefrown'),default='gate')
    args=parser.parse_args()
    result=verify(args.dll,args.stage)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
