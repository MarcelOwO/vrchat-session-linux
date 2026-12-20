#!/usr/bin/env python3
"""Compare translated scalar filters with isolated original instructions."""
import argparse
import json
import random
import struct
from pathlib import Path

from eye_oracle import EyeOracle, EXPECTED_SHA256
from sranipal_linux.eye_filters import initialize_scalar, update_scalar

def verify(dll):
    oracle = EyeOracle(dll)
    rng = random.Random(1311)
    profiles = [(.8,10,.001,20.5),(.8,10,.02,.05),
                (.5,10,.02,.05),(.1,10,.001,.05),(.1,3,.02,20.5)]
    steps = 0
    def bits(value):
        return struct.unpack('<I',struct.pack('<f',value))[0]
    for initial, covariance, q, noise in profiles:
        # Canary verifies retained gain/padding, not just computed value.
        memory = bytearray([0x5a]*32)
        oracle.uc.mem_write(oracle.OUTPUT,bytes(memory))
        for attempt in range(2):
            # Second initialization must be a no-op, even with new arguments.
            x = initial if attempt == 0 else 99
            initialize_scalar(memory,0,x,covariance,q,noise)
            oracle.uc.reg_write(oracle.reg.UC_X86_REG_RDX,oracle.OUTPUT)
            oracle._invoke(0x10d00,rcx=oracle.STATE,xmm=(0,x,covariance),
                           stack_args=(bits(q),bits(noise)))
            if bytes(memory) != bytes(oracle.uc.mem_read(oracle.OUTPUT,32)):
                raise AssertionError('Scalar initialization state differs')
        for index in range(1000):
            measurement = (0,1,-1,.5)[index%4] if index<40 else rng.uniform(-2,2)
            value = update_scalar(memory,0,measurement)
            oracle.uc.reg_write(oracle.reg.UC_X86_REG_RDX,oracle.OUTPUT)
            oracle._invoke(0x10da0,rcx=oracle.STATE,xmm=(0,measurement))
            original = bytes(oracle.uc.mem_read(oracle.OUTPUT,32))
            if bytes(memory) != original:
                raise AssertionError(f'Scalar state differs at profile {q,noise}, frame {index}')
            returned = oracle.uc.reg_read(oracle.reg.UC_X86_REG_XMM0)&0xffffffff
            if bits(value)!=returned:
                raise AssertionError('Scalar return value differs')
            steps+=1
    return {'source_sha256':EXPECTED_SHA256,'method':'Independent Python translation versus isolated original scalar-filter instructions',
            'profiles':len(profiles),'updates':steps,'all_32_state_bytes_bit_exact':True,
            'return_values_bit_exact':True,'initialize_once_verified':True,
            'hardware_verified':False,'complete_eye_postprocessor_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.dll)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
