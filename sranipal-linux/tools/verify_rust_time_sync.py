#!/usr/bin/env python3
"""Native clock history/reply conformance, with no physical device operations."""
import argparse
import gc
import hashlib
import importlib
import json
import os
from pathlib import Path
import random
from unittest.mock import patch
from sranipal_linux.time_sync import TimeSyncEstimator,legacy_clock_request,parse_legacy_clock_response,parse_ctrl1_clock_response,tracker_clock_setup
from sranipal_linux.rust_library import default_library

def state(e):
    return (e.samples,e.offset,e.last_sample,e.selected_sample,
            e.last_sample is e.selected_sample,
            tuple(x is e.selected_sample for x in e.samples),tuple(x is e.last_sample for x in e.samples))
def invoke(function,*args,**kwargs):
    try:return ('ok',function(*args,**kwargs))
    except (ValueError,TypeError):return ('rejected',)

def verify(engine=None,service=None):
    rng=random.Random(0x20261124)
    counts={'state_operations':0,'state_comparisons':0,'accepted_samples':0,'slow_samples':0,
            'invalid_samples':0,'resets':0,'replay_offsets':0,'codecs':0}
    a=TimeSyncEstimator(backend='python');b=TimeSyncEstimator(backend='rust')
    try:
        for i in range(12000):
            choice=rng.randrange(100)
            if choice<3:
                a.reset();b.reset();counts['resets']+=1
            elif choice<5:
                value=rng.choice((None,-(1<<63),(1<<63)-1,rng.randrange(-100000,100000)))
                a.offset=value;b.offset=value;counts['replay_offsets']+=1
            else:
                base=a.samples[-1].host_after if a.samples else rng.choice((0,10000,(1<<62)-100000000))
                before=base+rng.choice((0,1,29999,30000,30001,29999999,30000000,30000001))
                delay=rng.choice((0,1,2,10,100,1000,6000,6001,7000))
                device=rng.choice((0,(1<<62)-1,max(0,before-rng.randrange(100000))))
                values=(before,before+delay,device)
                if choice<12:values=rng.choice(((True,1,0),(-1,10,0),(1,0,0),(0,0,1<<62),(0,1,0)))
                result=invoke(a.update,*values);actual=invoke(b.update,*values)
                assert result==actual,(i,values,result,actual)
                counts['invalid_samples' if result[0]=='rejected' else 'accepted_samples' if result[1] else 'slow_samples']+=1
            assert state(a)==state(b),(i,state(a),state(b))
            if b.last_sample is not None:assert b.last_sample is b.last_sample
            assert len(b._cache)<=11
            counts['state_operations']+=1;counts['state_comparisons']+=1
    finally:b.close()
    def compare(fn,*args):
        assert invoke(fn,*args,backend='python')==invoke(fn,*args,backend='rust'),(fn.__name__,args)
        counts['codecs']+=1
    compare(legacy_clock_request)
    for kind in ('ctrl1','legacy-out','legacy-in','unknown'):compare(tracker_clock_setup,kind)
    for _ in range(2000):
        compare(parse_legacy_clock_response,rng.randbytes(22));compare(parse_ctrl1_clock_response,rng.randbytes(8))
    for length in range(41):
        for fn in (parse_legacy_clock_response,parse_ctrl1_clock_response):
            compare(fn,rng.randbytes(length));compare(fn,bytearray(length))
    original={}
    enabled=gc.isenabled();gc.disable()
    try:
        with patch.dict(os.environ,{'SRANIPAL_LINUX_WIRE':'rust'}):
            if engine is not None:original['estimator']=importlib.import_module('verify_time_sync').verify(engine,backend='rust')
            if service is not None:
                for name in ('tracker_clock_control','legacy_tracker_clock'):
                    original[name]=importlib.import_module('verify_'+name).verify(service)
    finally:
        if enabled:gc.enable()
    return {'seed':0x20261124,'rust_library_sha256':hashlib.sha256(default_library().read_bytes()).hexdigest(),
            'differential_cases':counts,'original_oracles':original,
            'scope':'Native estimator owns history, last/selected samples and offset; USB clock request/reply codecs also native',
            'limitations':['Host clock reads, USB transfer submission, timeout/fallback/retry policies and synchronization scheduling remain Python.',
                           'Original estimator oracle compares acceptance and offsets; full history and sample-view identity compare with Python.',
                           'The original USB transport and stack-cookie calls are stubbed; failure-path observations do not establish Rust USB I/O.',
                           'No live Rust hardware throughput, clock accuracy or optical accuracy is established.'],
            'device_commands_sent':0}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--engine',type=Path);p.add_argument('--service',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=verify(a.engine,a.service);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
