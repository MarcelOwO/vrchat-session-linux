#!/usr/bin/env python3
"""Compare both Rust eye expression versions with Python and isolated originals."""
import argparse
import gc
import hashlib
import json
from pathlib import Path
import struct

import numpy as np

from sranipal_linux.eye_postprocess import EyePostprocessor, EyePostprocessorV1, initialize_eye_state
from sranipal_linux.rust_eye import RustEyePostprocessor, default_library


def trajectories():
    rng=np.random.default_rng(20261120)
    for flags in ((False,False),(True,False),(False,True),(True,True)):
        frames=[]
        for index in range(1400):
            raw=rng.uniform(0,1,5).astype(np.float32)
            if index<400:raw[:]=[1,.8,.8,.2,.3]
            elif index<800:raw[:3]=[1,.001,.001]
            elif index<1000:raw[:]=0
            frames.append((raw,flags,None))
        yield 'fixed-origins-'+''.join(str(int(v)) for v in flags),frames
    frames=[]
    for index in range(1600):
        raw=rng.uniform(0,1.2,5).astype(np.float32)
        if index<300:raw[:]=[1,.8,.8,.2,.3]
        elif index<700:raw[:3]=[1,.001,.001]
        elif index<900:raw[:]=0
        if 1000<=index<1020:
            raw[0]=np.nextafter(np.float32(.05),np.float32(0)) if index%2 else np.float32(.05)
        seed=2**31-1 if index==1300 else None
        frames.append((raw,(index%4 in (1,3),index%4 in (2,3)),seed))
    yield 'changing-origins-thresholds-counter-wrap',frames


def verify(library,dll=None):
    if dll is not None:
        from eye_oracle import EyeOracle
        gc.disable()
    cases=[]
    # Initializer boundaries include bytes intentionally retained by the source.
    import ctypes as C
    lib=RustEyePostprocessor(library=library)._library
    for pattern in (0,0xa5,0x5a,0xff):
        memory=(C.c_ubyte*864)(*([pattern]*864))
        assert lib.srl_eye_initialize(memory,864)==0
        assert bytes(memory)==initialize_eye_state(bytearray([pattern]*864))
        if dll is not None:
            oracle=EyeOracle(dll)
            oracle.uc.mem_write(oracle.STATE,bytes([pattern]*864))
            oracle._invoke(0x10200,rcx=oracle.STATE)
            assert bytes(memory)==oracle.state()
    for version,cls in ((1,EyePostprocessorV1),(2,EyePostprocessor)):
        for name,frames in trajectories():
            py,rust=cls(),RustEyePostprocessor(version,library=library)
            original=EyeOracle(dll,version=version) if dll is not None else None
            assert py.memory==rust.memory
            if original is not None:assert original.state()==bytes(rust.memory)
            inputs,outputs,states=(hashlib.sha256() for _ in range(3))
            for index,(raw,flags,seed) in enumerate(frames):
                if seed is not None:
                    for o in (4,8,0xc,0x10,0x14,0x18,0x1c,0x20,0x24,0x70,0x74,0x78,0x7c):
                        for p in (py,rust):struct.pack_into('<i',p.memory,o,seed)
                        if original is not None:original.uc.mem_write(original.STATE+o,struct.pack('<i',seed))
                kw=dict(left_origin_valid=flags[0],right_origin_valid=flags[1])
                expected,actual=py.step(raw,**kw),rust.step(raw,**kw)
                if expected.tobytes()!=actual.tobytes() or py.memory!=rust.memory:
                    raise AssertionError(f'v{version} {name} frame {index}: Python output/state differs')
                if original is not None:
                    reference=struct.pack(f'<{len(actual)}f',*original.step(raw,**kw))
                    if actual.tobytes()!=reference or bytes(rust.memory)!=original.state():
                        offsets=[hex(i) for i,(a,b) in enumerate(zip(rust.memory,original.state())) if a!=b]
                        raise AssertionError(f'v{version} {name} frame {index}: original output/state differs at {offsets[:20]}')
                inputs.update(raw.tobytes()+bytes(flags)+struct.pack('<q',seed if seed is not None else -1))
                outputs.update(actual.tobytes());states.update(rust.memory)
            cases.append({'version':version,'case':name,'frames':len(frames),
                'inputs_sha256':inputs.hexdigest(),'outputs_sha256':outputs.hexdigest(),
                'states_sha256':states.hexdigest(),'python_outputs_and_full_state_bit_exact':True,
                'original_outputs_and_full_state_bit_exact':True if original is not None else None})
            print(f'v{version} {name}: {len(frames)} frames matched',flush=True)
    return {'library':str(Path(library).resolve()),
        'library_sha256':hashlib.sha256(Path(library).read_bytes()).hexdigest(),
        'dll_sha256':hashlib.sha256(Path(dll).read_bytes()).hexdigest() if dll is not None else None,
        'frames_compared':sum(case['frames'] for case in cases),'cases':cases,
        'initializer_canary_patterns':[0,0xa5,0x5a,0xff],
        'initializer_untouched_bytes_match_original':True if dll is not None else None,
        'method':'Rust release C ABI versus independent Python and optional isolated original eye initializer and numeric instructions in Unicorn',
        'hardware_accessed':False,'vendor_process_started':False,
        'limits':['Finite synthetic trajectories cannot prove all possible inputs.',
                  'Compares six v1 or30 v2 output slots and all864 state bytes; does not compare model inference, gaze acquisition, calibration or worker scheduling.',
                  'No measured physical accuracy or end-to-end performance claim.']}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--library',type=Path,default=default_library())
    parser.add_argument('--dll',type=Path,help='Authorized original EyePredictionModule.dll')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.library,args.dll)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(f"Compared {result['frames_compared']} frames across both eye versions",flush=True)
