#!/usr/bin/env python3
"""Stateful offline image-pair replay plus original isolated sampling/gate oracle."""
import argparse
import dataclasses
import gc
import hashlib
import json
import os
from pathlib import Path
import random
import struct
from unittest.mock import patch
from sranipal_linux.limited_image_conversion import LimitedImage,LimitedImageAssembler,_sequence_gate
from sranipal_linux.rust_images import sequence_gate
from sranipal_linux.rust_library import default_library

def bits(value):
    if isinstance(value,float):return struct.pack('<d',value)
    if dataclasses.is_dataclass(value):return bits(dataclasses.asdict(value))
    if isinstance(value,dict):return {k:bits(v) for k,v in value.items()}
    if isinstance(value,(tuple,list)):return tuple(map(bits,value))
    return value

def snapshot(a):
    return bits((a.previous_frame,a.pending,a.pending_arrivals,a.max_pending_age,a.expired_pending_images))

def invoke(a,operation):
    try:return ('ok',bits(operation(a)))
    except (ValueError,TypeError,RuntimeError) as e:return (type(e).__name__,)

def verify(service=None):
    rng=random.Random(0x20261123)
    counts={'sequence_gates':0,'stateful_operations':0,'state_comparisons':0,'pairs':0,
            'rejected_operations':0,'expired_images':0,'reset_operations':0,'configuration_operations':0}
    for _ in range(10000):
        previous=rng.randrange(2**32);sequence=(previous+rng.choice((0,1,2,-1,0x80000000)))&0xffffffff
        first=bool(rng.randrange(2));second=bool(rng.randrange(2))
        assert _sequence_gate(previous,first,second,sequence)==sequence_gate(previous,first,second,sequence)
        counts['sequence_gates']+=1
    for initial_age in (None,.5,1e-4):
        a=LimitedImageAssembler(backend='python');b=LimitedImageAssembler(backend='rust');now=[0.]
        try:
            if initial_age is not None:
                for obj in (a,b):obj.configure_freshness(initial_age,clock=lambda:now[0])
            for case in range(4000):
                choice=rng.randrange(100)
                if choice<4:
                    operation=lambda obj:obj.reset();counts['reset_operations']+=1
                elif choice<8:
                    maximum=rng.choice((.5,1e-4,2.,0.,-1.,float('inf'),True))
                    operation=lambda obj:obj.configure_freshness(maximum,clock=lambda:now[0])
                    counts['configuration_operations']+=1
                else:
                    if rng.randrange(25)==0:now[0]=rng.choice((float('nan'),float('inf'),True,'bad'))
                    else:
                        previous_arrivals=[x for x in a.pending_arrivals if x is not None]
                        base=previous_arrivals[0] if previous_arrivals else rng.uniform(-100,100)
                        now[0]=base+rng.choice((0.,-0.,-1.,a.max_pending_age or .5,(a.max_pending_age or .5)+1e-9,100.))
                    frame=(a.previous_frame+rng.choice((0,1,1,2,3,-1,0x80000000)))&0xffffffff
                    eye=rng.randrange(2);timestamp=rng.choice((0,2**64-1,rng.randrange(2**64)))
                    pixels=bytes([rng.randrange(256)])*10000
                    if rng.randrange(30)==0:
                        eye,frame,timestamp,pixels=rng.choice(((2,frame,timestamp,pixels),(True,frame,timestamp,pixels),
                            (eye,-1,timestamp,pixels),(eye,frame,2**64,pixels),(eye,frame,True,pixels),
                            (eye,frame,timestamp,pixels[:-1])))
                    image=LimitedImage(eye,frame,timestamp,pixels)
                    operation=lambda obj:obj.push(image)
                py=invoke(a,operation);native=invoke(b,operation)
                assert py==native,(initial_age,case,py,native)
                assert snapshot(a)==snapshot(b),(initial_age,case,'state mismatch')
                counts['stateful_operations']+=1;counts['state_comparisons']+=1
                if py[0]!='ok':counts['rejected_operations']+=1
                elif isinstance(py[1],dict) and 'first' in py[1]:counts['pairs']+=1
            counts['expired_images']+=a.expired_pending_images
        finally:b.close()
    oracle=None
    if service is not None:
        from verify_limited_image_conversion import verify as original
        enabled=gc.isenabled();gc.disable()
        try:
            with patch.dict(os.environ,{'SRANIPAL_LINUX_WIRE':'rust'}):oracle=original(service,sequence_gate=sequence_gate)
        finally:
            if enabled:gc.enable()
    return {'seed':0x20261123,'rust_library_sha256':hashlib.sha256(default_library().read_bytes()).hexdigest(),
            'differential_cases':counts,'original_sampling_and_gate':oracle,
            'scope':'Rust-owned pairing/expiry state compared with Python; original isolated sampling and sequence gate compared directly with Rust',
            'limitations':['The original oracle does not execute the full image callback or pairing owner.',
                           'Arrival expiry is a Linux host policy; Windows timeout remains unknown.',
                           'No physical I/O, device clock validation, optical accuracy or live Rust performance evidence.'],
            'device_commands_sent':0}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--service',type=Path);p.add_argument('--output',type=Path,required=True)
    args=p.parse_args();result=verify(args.service);args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
