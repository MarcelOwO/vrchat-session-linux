#!/usr/bin/env python3
"""Offline typed-event/record parity and isolated original service comparisons."""
import argparse
import gc
import hashlib
import importlib
import json
import os
from pathlib import Path
import random
import struct
from unittest.mock import patch
from sranipal_linux.tobii_wearable import decode_wearable_payload,wearable_native_record,wearable_callback_record,DecodeError
from sranipal_linux.tobii_foveated import decode_foveated_payload,foveated_native_record
from sranipal_linux.tobii_foveated_callback import foveated_callback_record
from sranipal_linux.limited_image_event import decode_limited_image_fields
from sranipal_linux.image_collection import image_collection_from_fields
from sranipal_linux.limited_image_conversion import LimitedRegion,sample_limited_region,limited_image_from_fields
from sranipal_linux.rust_payload import pack_fields
from sranipal_linux.rust_library import default_library

def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
def uint(value,tag=2):return typed(tag,struct.pack('>I',value))
def descriptor(value):return uint(value,5)
def packet(fields):return descriptor((len(fields)<<16)|0xbb8)+b''.join(descriptor(0x20bb9)+uint(k)+v for k,v in fields)
def fixed(rng):return typed(3,struct.pack('>i',rng.choice([-2**31,2**31-1,16777217,-16777217,0,rng.randrange(-2**31,2**31)])))
def wide(rng):return typed(4,struct.pack('>q',rng.choice([-2**63,2**63-1,0,rng.randrange(-2**63,2**63)])))
def region(rng,eye):
    return descriptor(0x932c8)+uint(eye)+fixed(rng)+fixed(rng)+b''.join(uint(x) for x in [3,7,200,200,208,11])
def fields_for(kind,rng):
    fields=[]
    for identity in range(1,{1:34,2:7,3:16}[kind]):
        if identity==1:value=typed(6,struct.pack('>Q',rng.randrange(2**64)))
        elif (kind==1 and identity in (2,4,8,10,18,20)) or (kind==2 and identity in (3,4,5)):
            value=descriptor(0x31f42)+b''.join(fixed(rng) for _ in range(3))
        elif (kind==1 and identity in (6,7,12,13,29)) or (kind==2 and identity==6):value=fixed(rng)
        elif kind==1 and identity in (16,17):value=descriptor(0x21f40)+wide(rng)+wide(rng)
        elif kind==1 and identity in (23,25):value=descriptor(0x21f43)+fixed(rng)+fixed(rng)
        elif kind==3 and identity==8:
            n=rng.randrange(1,11);value=descriptor(((n+1)<<16)|0x100)+uint(rng.randrange(2**32))
            value+=b''.join(region(rng,rng.randrange(2)) for _ in range(n))
        elif kind==3 and identity==14:
            n=rng.randrange(65);value=descriptor(((n+1)<<16)|0x100)+uint(rng.randrange(2**32))
            value+=b''.join(descriptor(0x42ee0)+b''.join(uint(rng.randrange(2**32)) for _ in range(3))+fixed(rng) for _ in range(n))
        elif kind==3 and identity==15:
            blob=rng.randbytes(208*200+11);value=typed(0x15,struct.pack('>I',len(blob))+blob)
        else:value=uint(8 if kind==3 and identity==2 else rng.randrange(2**32))
        fields.append((identity,value))
    return fields

def verify(service=None):
    rng=random.Random(0x5050508)
    counts=dict(decoded_events=0,native_records=0,callback_records=0,image_projections=0,pixel_samples=0,mutated_events=0)
    decoders={1:decode_wearable_payload,2:decode_foveated_payload,3:decode_limited_image_fields}
    projectors={1:wearable_native_record,2:foveated_native_record,3:image_collection_from_fields}
    callbacks={1:wearable_callback_record,2:foveated_callback_record}
    def outcome(decode,data,backend):
        try:return ('ok',decode(data,backend=backend))
        except DecodeError:return ('invalid',)
    for kind in (1,2,3):
        for case in range(400):
            fields=fields_for(kind,rng)
            if case%2:fields+=fields_for(kind,rng)
            fields+=[(0xffffffff,descriptor(0x20077)+typed(7,b'unknown')+descriptor(0x10042)+uint(7))]
            rng.shuffle(fields);data=packet(fields)
            py=decoders[kind](data,backend='python');rust=decoders[kind](data,backend='rust')
            assert py==rust,(kind,case)
            assert pack_fields(kind,py)==pack_fields(kind,rust)
            counts['decoded_events']+=1
            a=projectors[kind](py,backend='python');b=projectors[kind](rust,backend='rust');assert a==b
            counts['native_records']+=1
            if kind in callbacks:
                initial=rng.randbytes(252 if kind==1 else 52)
                assert callbacks[kind](a,initial,backend='python')==callbacks[kind](b,initial,backend='rust')
                counts['callback_records']+=1
            else:
                assert limited_image_from_fields(py,backend='python')==limited_image_from_fields(rust,backend='rust')
                counts['image_projections']+=1
            for mode in range(5):
                bad=bytearray(data)
                if mode==0:bad=bad[:rng.randrange(len(bad))]
                elif mode==1:bad+=b'\0'
                else:
                    index=rng.randrange(len(bad));bad[index]^=rng.randrange(1,256)
                assert outcome(decoders[kind],bytes(bad),'python')==outcome(decoders[kind],bytes(bad),'rust'),(kind,case,mode)
                counts['mutated_events']+=1
    for _ in range(400):
        stride=rng.randrange(200,400);offset=rng.randrange(200);data=rng.randbytes(stride*200+offset)
        region=LimitedRegion(rng.randrange(2),200,200,stride,offset)
        assert sample_limited_region(data,region,bits_per_pixel=8,backend='python')==sample_limited_region(data,region,bits_per_pixel=8,backend='rust')
        counts['pixel_samples']+=1
    # Arbitrary migration records include signed zero, infinities and NaNs;
    # the source oracle below also exercises explicit wearable clamp bit patterns.
    for kind in (1,2):
        for _ in range(1000):
            native=rng.randbytes(208 if kind==1 else 56);initial=rng.randbytes(252 if kind==1 else 52)
            assert callbacks[kind](native,initial,backend='python')==callbacks[kind](native,initial,backend='rust')
            counts['callback_records']+=1
    original={}
    if service:
        enabled=gc.isenabled();gc.disable()
        try:
            with patch.dict(os.environ,SRANIPAL_LINUX_WIRE='rust'):
                for name in ('tobii_wearable','tobii_foveated','foveated_callback','limited_image_event','limited_image_conversion','wearable_unknown_fields'):
                    original[name]=importlib.import_module('verify_'+name).verify(service)
        finally:
            if enabled:gc.enable()
    return dict(rust_library_sha256=hashlib.sha256(default_library().read_bytes()).hexdigest(),random_seed=0x5050508,
                differential_cases=counts,original_oracles=original,device_operations=0,
                limits=['Original wearable callback oracle covers fixed-point packets and 13 binary32 clamp patterns per axis; other arbitrary records compare the Linux backends.',
                        'Image pairing/expiry, USB/HID/V4L2 I/O, authorization, calibration and runtime ownership remain Python.',
                        'No live Rust acquisition, optical accuracy, reconnect or performance established.'])

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--service',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=verify(a.service);a.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(dict(cases=result['differential_cases'],original_oracles=list(result['original_oracles']))))
