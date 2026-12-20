#!/usr/bin/env python3
"""Offline wire differential tests and isolated original service comparisons."""
import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import random
import struct
from unittest.mock import patch
from sranipal_linux.tobii_protocol import ServiceMessage,ServiceFramer,ServiceProtocolError,RequestBroker
from sranipal_linux.tobii_link import PlatformUsbFramer,UsbServiceFramer,platform_usb_writes,wrap_service_message
from sranipal_linux.tobii_commands import TobiiCommand
from sranipal_linux.rust_library import default_library

def verify(service):
    rng=random.Random(0x20261121)
    counts={'encoded_messages':0,'fragment_batches':0,'feed_results':0,'finish_results':0,'broker_actions':0}
    for _ in range(300):
        m=ServiceMessage(*(rng.randrange(2**32) for _ in range(5)),rng.randbytes(rng.randrange(20000)))
        py=m.encode(backend='python');native=m.encode(backend='rust');assert py==native
        counts['encoded_messages']+=1
        channel=rng.randrange(12)
        assert platform_usb_writes(py,channel=channel,backend='python')==platform_usb_writes(py,channel=channel,backend='rust')
        counts['fragment_batches']+=1
    def outcome(fn,*args):
        try:return ('ok',fn(*args))
        except Exception as e:
            return (type(e).__name__,getattr(e,'pending',None))
    for profile in ['service','total','excludes-prefix','platform']:
        for _ in range(40):
            channel=rng.randrange(12)
            factory=(lambda backend:ServiceFramer(backend=backend)) if profile=='service' else (
                (lambda backend:PlatformUsbFramer(channel=channel,backend=backend)) if profile=='platform' else
                (lambda backend:UsbServiceFramer(length_mode=profile,backend=backend)))
            framers=[factory(b) for b in ['python','rust']]
            messages=[ServiceMessage(0x53 if i%2 else 0x52,i,0,0x505+i,i%5,rng.randbytes(rng.randrange(800))).encode(backend='python') for i in range(12)]
            if profile=='service':wire=b''.join(messages)
            elif profile=='platform':
                inner=b''.join(messages);wire=b''
                while inner:
                    n=rng.randrange(1,1000);part,inner=inner[:n],inner[n:]
                    wire+=struct.pack('<II',1<<channel,len(part)+8)+part
                    junk=rng.randbytes(13);wire+=struct.pack('<II',0,len(junk)+8)+junk
            else:wire=b''.join(wrap_service_message(m,length_mode=profile,direction=rng.randrange(2**32),backend='python') for m in messages)
            try:
                position=0
                while position<len(wire):
                    n=rng.randrange(1,500);part=wire[position:position+n];position+=n
                    assert outcome(framers[0].feed,part)==outcome(framers[1].feed,part);counts['feed_results']+=1
                    assert outcome(framers[0].finish)==outcome(framers[1].finish);counts['finish_results']+=1
                assert outcome(framers[0].finish)==('ok',None)
                for malformed in [b'\xff'*40,b'\0'*8]:
                    for f in framers:f.reset()
                    assert outcome(framers[0].feed,malformed)==outcome(framers[1].feed,malformed);counts['feed_results']+=1
                    assert outcome(framers[0].finish)==outcome(framers[1].finish);counts['finish_results']+=1
            finally:
                for f in framers:f.close()
    now=[0.];brokers=[RequestBroker(clock=lambda:now[0],timeout=1,max_pending=8,backend=b) for b in ['python','rust']]
    try:
        for _ in range(4000):
            now[0]+=rng.random()*.1;action=rng.choice(['request','accept','expire','cancel','disconnect'])
            identity=rng.randrange(1,max(2,brokers[0]._next_id+3));opcode=rng.choice([1010,1020,0x505])
            if action=='request':args=(lambda identity:TobiiCommand(opcode,identity),)
            elif action=='accept':args=(ServiceMessage(0x52,identity,0,opcode,0,b''),)
            elif action=='cancel':args=(identity,)
            else:args=()
            first=outcome(getattr(brokers[0],action),*args);second=outcome(getattr(brokers[1],action),*args)
            assert first==second,(action,first,second)
            assert brokers[0].pending_count==brokers[1].pending_count
            assert brokers[0].generation==brokers[1].generation
            counts['broker_actions']+=1
    finally:
        for b in brokers:b.close()
    original=None
    if service:
        from verify_tobii_protocol import verify as inner
        from verify_platform_usb_framing import verify as usb
        enabled=gc.isenabled();gc.disable()
        try:
            with patch.dict(os.environ,SRANIPAL_LINUX_WIRE='rust'):
                original={'service_messages':inner(service),'platform_usb':usb(service)}
        finally:
            if enabled:gc.enable()
    return {'rust_library_sha256':hashlib.sha256(default_library().read_bytes()).hexdigest(),
            'random_seed':0x20261121,'differential_cases':counts,'original_oracles':original,
            'device_operations':0,'limits':['USB endpoints, OS locks and callbacks are stubbed in original-instruction comparisons.',
                'This verifier covers inner headers/prefixes, USB framing and local pending-request ownership; command/reply codecs and typed event payloads are verified separately.',
                'Request deadlines/cancellation are existing host policy, not proof of original Windows request timing.',
                'No physical USB/HID acquisition, reconnect, optical accuracy or live Rust throughput established.']}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--service',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=verify(a.service);a.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({'cases':result['differential_cases'],'original_oracles':result['original_oracles'] is not None}))
