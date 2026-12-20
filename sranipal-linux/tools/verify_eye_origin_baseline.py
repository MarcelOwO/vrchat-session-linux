#!/usr/bin/env python3
"""Check invalid-origin baseline branches against original instructions."""
import argparse
import json
from pathlib import Path
import random
import struct
import numpy as np
from eye_oracle import EyeOracle, EXPECTED_SHA256
from sranipal_linux.eye_postprocess import update_invalid_origin_baseline, update_frown_baseline

def verify(dll,kind='origin'):
    oracle=EyeOracle(dll)
    rng=random.Random(0x12b70)
    cases=0
    function=update_invalid_origin_baseline if kind=='origin' else update_frown_baseline
    rva=0x12b70 if kind=='origin' else 0x10ee0
    counter_base,reference_base,baseline_base,covariance_base,q_base,r_base,output_base=(
        (0x10,0x38,0x2d8,0x2e8,0x300,0x2f0,2) if kind=='origin' else
        (0x20,0x28,0x328,0x338,0x350,0x340,6))
    for eye in (0,1):
        for counter in (0,24,25,26,0x7fffffff,0xffffffff):
            for close in (False,True):
                for repeat in range(20):
                    memory=bytearray(rng.randbytes(0x360))
                    v=np.frombuffer(memory,dtype='<f4')
                    baseline=np.float32(rng.uniform(.1,.9))
                    v[reference_base//4+eye]=baseline
                    v[baseline_base//4+eye]=rng.uniform(0,1)
                    v[covariance_base//4+eye]=rng.uniform(.01,1)
                    for i in range(4):
                        v[q_base//4+i]=rng.uniform(.001,.1)
                        v[r_base//4+i]=rng.uniform(.01,1)
                    struct.pack_into('<I',memory,counter_base+4*eye,counter)
                    output=[rng.uniform(0,1) for _ in range(30)]
                    output[eye+output_base]=float(baseline)+(0.01 if close else .2)
                    oracle.uc.mem_write(oracle.STATE,bytes(memory))
                    function(memory,output,25,.05,eye)
                    oracle.uc.mem_write(oracle.OUTPUT,struct.pack('<30f',*output))
                    oracle.uc.reg_write(oracle.reg.UC_X86_REG_RDX,oracle.OUTPUT)
                    oracle.uc.reg_write(oracle.reg.UC_X86_REG_R8,25)
                    oracle._invoke(rva,rcx=oracle.STATE,xmm=(0,0,.05),stack_args=(eye,))
                    if bytes(memory)!=oracle.state():
                        raise AssertionError(f'Origin baseline mismatch {eye,counter,close,repeat}')
                    cases+=1
    return {'source_sha256':EXPECTED_SHA256,'cases':cases,
            'method':f'Independent {kind} baseline translation versus isolated original instructions',
            'eyes_tested':2,'counter_values_hex':['0','18','19','1a','7fffffff','ffffffff'],
            'both_noise_profiles_tested':True,'all_864_state_bytes_bit_exact':True,
            'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--kind',choices=('origin','frown'),default='origin')
    args=parser.parse_args()
    result=verify(args.dll,args.kind)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
