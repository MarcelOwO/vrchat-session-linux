#!/usr/bin/env python3
"""Compare Rust gaze banks and property transitions with isolated camera code."""
import argparse
import gc
import hashlib
import json
import math
from pathlib import Path
import random
import struct

from sranipal_linux.frames import Verbose
from sranipal_linux.gaze_filter import GazeSensitivity, GazeSmoother
from sranipal_linux.rust_gaze import RustGazeSmoother, encode_state, default_library


def vectors(verbose):
    return (verbose.combined.eye.origin_mm, verbose.combined.eye.direction,
            verbose.left.origin_mm, verbose.left.direction, verbose.right.origin_mm, verbose.right.direction)


def defined_state(bank):
    # Seven bytes of padding follow each original low-pass initialized flag.
    return b''.join(bank[i*88:i*88+57]+bank[i*88+64:i*88+81] for i in range(18))


class Original:
    def __init__(self, dll):
        from verify_gaze_sensitivity import CameraReplay, DLL_SHA256
        from unicorn import x86_const
        raw=Path(dll).read_bytes()
        if hashlib.sha256(raw).hexdigest()!=DLL_SHA256:raise ValueError('Unexpected EyeCameraModule.dll')
        self.reg=x86_const
        self.replay=CameraReplay(raw)
        self.cameras=[]
        self.clock=self.replay.stop+0x200
        self.clock_value=self.replay.base_memory+0x6f00
        # A fixed load stub avoids Unicorn retaining translated immediate
        # constants when self-modifying clock code would otherwise be reused.
        self.replay.uc.mem_write(self.clock,b'\x48\xa1'+struct.pack('<Q',self.clock_value)+b'\xc3')
        self.replay.uc.mem_write(self.replay.base+0xd268,struct.pack('<Q',self.clock))

    def construct(self):
        camera=self.replay.construct(len(self.cameras));self.cameras.append(camera);return camera

    def step(self,camera,verbose,ticks):
        replay=self.replay;uc=replay.uc;r=self.reg
        uc.mem_write(self.clock_value,struct.pack('<Q',ticks))
        target=replay.base_memory+0x7000;output=replay.output;state=camera[2];sp=replay.stack+0xff08
        uc.mem_write(target,bytes(verbose));uc.mem_write(output-8,b'\xa5'*88)
        uc.mem_write(sp,struct.pack('<Q',replay.stop))
        uc.mem_write(sp+0x28,struct.pack('<4Q',state+9*88,state+12*88,state+15*88,output))
        for reg,value in ((r.UC_X86_REG_RSP,sp),(r.UC_X86_REG_RCX,target),(r.UC_X86_REG_RDX,state),
                          (r.UC_X86_REG_R8,state+3*88),(r.UC_X86_REG_R9,state+6*88)):
            uc.reg_write(reg,value)
        uc.emu_start(replay.base+0x39d0,replay.stop,count=100000)
        assert uc.reg_read(r.UC_X86_REG_RIP)==replay.stop
        assert uc.mem_read(target,200)==bytes(verbose)
        assert uc.mem_read(output-8,8)==b'\xa5'*8 and uc.mem_read(output+72,8)==b'\xa5'*8
        enabled,_=replay.state(camera)
        expected=Verbose.from_buffer_copy(bytes(verbose))
        if enabled:
            filtered=struct.unpack('<18f',uc.mem_read(output,72))
            for index,vector in enumerate(vectors(expected)):vector.x,vector.y,vector.z=filtered[3*index:3*index+3]
        return bytes(expected)


def verify(library,dll=None):
    if dll is not None:gc.disable()
    original=Original(dll) if dll is not None else None
    py_setting,rust_setting=GazeSensitivity(),GazeSensitivity()
    python=[GazeSmoother(py_setting)];rust=[RustGazeSmoother(rust_setting,library=library)]
    cameras=[original.construct()] if original is not None else []
    rng=random.Random(20261120);ticks=0;frames=0
    inputs,outputs,states=(hashlib.sha256() for _ in range(3));cases=[]

    def check(index):
        expected,actual=encode_state(python[index]),encode_state(rust[index])
        assert expected==actual, f'Python/Rust state differs for camera {index}'
        if original is not None:
            enabled,bank=original.replay.state(cameras[index])
            assert enabled==actual[0]
            assert defined_state(bank)==defined_state(actual[8:]), f'Original/Rust state differs for camera {index}'
            status,factor=original.replay.get(cameras[index])
            assert status==0 and factor==struct.pack('<d',rust[index].sensitivity)
        assert struct.pack('<d',python[index].sensitivity)==struct.pack('<d',rust[index].sensitivity)

    def run(count):
        nonlocal ticks,frames
        for n in range(count):
            index=n%len(rust);ticks+=rng.choice((0,1,8,16,100))
            sample=Verbose.from_buffer_copy(bytes((k+frames)%256 for k in range(200)))
            for vector in vectors(sample):vector.x,vector.y,vector.z=(rng.uniform(-100,100) for _ in range(3))
            expected=python[index].apply(sample,ticks/1000.)
            actual=rust[index].apply(sample,ticks/1000.)
            assert bytes(expected)==bytes(actual), f'Python/Rust output differs at frame {frames}'
            if original is not None:
                assert original.step(cameras[index],sample,ticks)==bytes(actual), f'Original/Rust output differs at frame {frames}'
            check(index)
            inputs.update(bytes(sample)+struct.pack('<QI',ticks,index));outputs.update(bytes(actual));states.update(encode_state(rust[index]))
            frames+=1

    run(200)
    factors=[('zero',0.),('negative-zero',-0.),('default',.007),('interior',.375),
             ('same-interior',.375),('subnormal',math.nextafter(0.,1.)),
             ('below-one',math.nextafter(1.,0.)),('one',1.),('one-again',1.),
             ('quiet-nan',struct.unpack('<d',bytes.fromhex('420000000000f87f'))[0]),
             ('negative-quiet-nan',struct.unpack('<d',bytes.fromhex('070000000000f8ff'))[0]),
             ('finite-recovery',.25),('below-zero',-.01),('above-one',math.nextafter(1.,math.inf)),
             ('positive-infinity',math.inf),('negative-infinity',-math.inf)]
    for name,value in factors:
        index=0 if len(rust)==1 else len(cases)%2
        rejected=value<0 or value>1
        for smoother in (python[index],rust[index]):
            before=encode_state(smoother),struct.pack('<d',smoother.sensitivity)
            try:smoother.set_sensitivity(value)
            except ValueError:
                assert rejected
                assert (encode_state(smoother),struct.pack('<d',smoother.sensitivity))==before
            else:assert not rejected
        if original is not None:
            status=original.replay.call(0x41c0,cameras[index][0],edx=2,xmm2=struct.unpack('<Q',struct.pack('<d',value))[0])
            assert status==int(rejected)
        # New cameras inherit the shared NaN factor, start bypassed, and must
        # still advance their independent filter histories before recovery.
        if name=='quiet-nan':
            python.append(GazeSmoother(py_setting));rust.append(RustGazeSmoother(rust_setting,library=library))
            if original is not None:cameras.append(original.construct())
        for camera in range(len(rust)):check(camera)
        run(200)
        cases.append({'case':name,'camera':index,'factor_bits':struct.pack('<d',value).hex(),
                      'rejected':rejected,'frames_after_set':200})
        print(f'{name}: states and200 frames matched',flush=True)
    return {'library':str(Path(library).resolve()),'library_sha256':hashlib.sha256(Path(library).read_bytes()).hexdigest(),
        'dll_sha256':hashlib.sha256(Path(dll).read_bytes()).hexdigest() if dll is not None else None,
        'frames_compared':frames,'scalar_updates_compared':frames*18,'cases':cases,
        'inputs_sha256':inputs.hexdigest(),'outputs_sha256':outputs.hexdigest(),'states_sha256':states.hexdigest(),
        'python_all_outputs_and_defined_state_bit_exact':True,
        'original_all_outputs_and_defined_state_bit_exact':True if original is not None else None,
        'shared_factor_bits_and_independent_camera_histories_checked':True,
        'original_bank_order':['combined_direction','combined_origin','left_origin','left_direction','right_origin','right_direction'],
        'bank_layout_evidence':'rust-gaze-layout-assembly.json',
        'method':'Rust release C ABI versus Python and optional original camera constructor/getter/setter/vector/scalar instructions; isolated allocation, fabs and supplied integer clock ticks',
        'hardware_trial_performed':False,'vendor_process_started':False,
        'limits':['Finite synthetic inputs cannot prove every possible input or floating-point environment.',
                  'Original comparisons exclude undefined seven-byte padding after each low-pass flag. Other retained numeric fields and flags are checked exactly.',
                  'Original clock is replaced with explicit ticks; this does not establish live clock mapping, calibration accuracy or end-to-end performance.']}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--library',type=Path,default=default_library())
    p.add_argument('--dll',type=Path,help='Authorized original EyeCameraModule.dll')
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=verify(a.library,a.dll)
    a.output.write_text(json.dumps(result,indent=2)+'\n')
    print(f"Compared {result['frames_compared']} gaze records / {result['scalar_updates_compared']} scalar updates",flush=True)
