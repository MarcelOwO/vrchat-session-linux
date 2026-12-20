#!/usr/bin/env python3
"""Offline Rust UVC conformance at bounded original helper/report boundaries."""
import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import pefile
from sranipal_linux.rust_uvc import transform, replay
from sranipal_linux.rust_library import default_library
from sranipal_linux.lip_camera import build_camera_mode_request
from sranipal_linux.lip_camera_exchange import camera_property_exchange
from sranipal_linux.lip_property_call import call_property_with_retry, property_header
from verify_lip_exchange_replay import EXPECTED_SHA256, reference_exchange, replay_scenarios
from verify_lip_sensor_setup import reference, reference_stream_switch
from verify_lip_full_mode_query import verify as verify_full_mode


def composed_python(request,writes,reads):
    iters={True:iter(writes),False:iter(reads)};seen={True:[],False:[]};waits=[]
    def operation(header,data):
        write=header==property_header('set',0)
        if not write and header!=property_header('get',0):raise AssertionError('Unexpected header')
        seen[write].append(data)
        return next(iters[write])
    def helper(write,data):
        result=call_property_with_retry('set' if write else 'get',0,data,operation,waits.append)
        return result.status,result.buffer
    result=camera_property_exchange(request,lambda b:helper(True,b),lambda b:helper(False,b),waits.append)
    return dict(status=result.status,write_status=result.write_status,write_calls=result.write_calls,
                read_calls=result.read_calls,last_marker=result.last_marker,buffer=result.buffer,
                wait_count=len(waits),write_inputs=tuple(seen[True]),read_inputs=tuple(seen[False]),
                physical_write_calls=len(seen[True]),physical_read_calls=len(seen[False]))


def expand(steps):
    result=[]
    for status,data in steps:
        count=3 if status==0 else 12
        for i in range(count-1):
            changed=bytes(b^((i+1)*7) for b in data)
            result.append((1 if i%2 else -2147467259,changed))
        result.append((status,data))
    return result


def verify(path):
    blob=path.read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED_SHA256:raise ValueError('Unexpected original camera DLL')
    pe=pefile.PE(data=blob);reports=[];outer=[];lower=[]
    for size in (64,384):
        for action,release in [(3,False),(4,True)]:
            native=transform(action,size)
            if native!=b''.join(reference(pe,size,release=release)):raise AssertionError('Original register reports differ')
            reports.append(dict(action=action,size=size,sha256=hashlib.sha256(native).hexdigest()))
        for stage in ('start','stop','release'):
            original,read_calls,returned=reference_stream_switch(pe,stage,size,0,0,[0x55])
            native=transform(6,size,bytes([stage=='start']))
            if original!=[native] or read_calls!=12 or returned!=0:raise AssertionError('Stream switch differs')
            reports.append(dict(stage=stage,size=size,sha256=hashlib.sha256(native).hexdigest(),missing_marker_reads=read_calls))
        if transform(5,size)!=build_camera_mode_request(size):raise AssertionError('Mode request differs')
    for size in (2,18,64,384):
        for name,request,writes,reads in replay_scenarios(size):
            expected=asdict(reference_exchange(path,request,writes,reads));expected.pop('events')
            actual=replay(request,writes,reads)
            for key,value in expected.items():
                if actual[key]!=value:raise AssertionError(f'Original/Rust {name} size={size} field={key}')
            if actual['physical_write_calls']!=actual['write_calls'] or actual['physical_read_calls']!=actual['read_calls']:
                raise AssertionError('Unexpected lower retries')
            outer.append(dict(name=name,size=size,write_calls=actual['write_calls'],read_calls=actual['read_calls'],wait_count=actual['wait_count']))
            # Compose the separately source-verified Python lower/outer helpers
            # with more than one operation per helper, retaining every mutation.
            writes,reads=expand(writes),expand(reads)
            if replay(request,writes,reads,lower_retry=True)!=composed_python(request,writes,reads):
                raise AssertionError(f'Composed lower/outer mismatch {name}, size={size}')
            lower.append(dict(name=name,size=size))
    full_mode=verify_full_mode(path)
    return dict(original_sha256=EXPECTED_SHA256,rust_library_sha256=hashlib.sha256(default_library().read_bytes()).hexdigest(),
                reports=reports,original_outer_exchange_cases=outer,composed_lower_exchange_cases=lower,
                original_full_mode_python_reference=full_mode,
                reference_evidence='lip-exchange-mutation-conformance.json',
                method='Native FFI replay versus bounded original outer-exchange instructions; setup/release/switch report boundaries; composed lower retry replay versus separately source-verified Python helpers.',
                scope='No Windows process, physical USB operation, calibration, throughput or live compatibility measured. Live Linux errno is immediate and separate from scripted HRESULT retries.')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('dll',type=Path);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();result=verify(args.dll);args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(dict(reports=len(result['reports']),original_outer_cases=len(result['original_outer_exchange_cases']),composed_lower_cases=len(result['composed_lower_exchange_cases']),output=str(args.output))))
