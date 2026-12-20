#!/usr/bin/env python3
"""Offline control codec comparisons; no commands are transmitted to devices."""
import argparse
import dataclasses
import gc
import hashlib
import importlib
import json
import os
from pathlib import Path
import random
import struct
from unittest.mock import patch
from sranipal_linux import tobii_commands as c
from sranipal_linux.eye_capture import Packet,protocol_upgrade_request,authorization_challenge_request,authorization_response,negotiated_protocol
from sranipal_linux.ppu_access import ppu_challenge,ppu_authorization,decode_ppu_state
from sranipal_linux.calibration import CalibrationReply
from sranipal_linux.calibration_results import decode_calibration_result
from sranipal_linux.device_properties import decode_device_property,decode_output_frequency_notification
from sranipal_linux.eye_device_info import decode_unit_information
from sranipal_linux.tracker_properties import decode_tracker_properties
from sranipal_linux.tracker_state import decode_tracker_state,tracker_runtime_record,parse_tracker_uint32
from sranipal_linux.tobii_protocol import ServiceMessage
from sranipal_linux.rust_library import default_library

def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
def uint(n,tag=2):return typed(tag,struct.pack('>I',n))
def blob(data,tag=0x15):return typed(tag,struct.pack('>I',len(data))+data)
def pair(a,b):return uint(0x22af8,5)+uint(a)+uint(b)
def field(i,s):return uint(0x22710,5)+uint(i)+blob(s,20)
def response(op,payload):return ServiceMessage(0x52,1,0,op,0,payload)
def bits(value):
    if isinstance(value,float):return struct.pack('<d',value)
    if dataclasses.is_dataclass(value):return bits(dataclasses.asdict(value))
    if isinstance(value,dict):return {k:bits(v) for k,v in value.items()}
    if isinstance(value,(tuple,list)):return tuple(map(bits,value))
    return value

def verify(service=None,camera=None,module=None):
    rng=random.Random(0x20261122);counts=dict(commands=0,replies=0,authorization=0,numeric=0,malformed=0,state_records=0)
    def compare(category,fn,*args,**kwargs):
        def invoke(backend):
            try:return ('ok',bits(fn(*args,**kwargs,backend=backend)))
            except ValueError:return ('rejected',)
        a=invoke('python');b=invoke('rust');assert a==b,(fn.__name__,args,a,b);counts[category]+=1
    simple=[c.calibration_start,c.calibration_stop,c.calibration_clear,c.calibration_retrieve,c.tracker_state_query,
            c.stream_types_query,c.unit_information,c.output_frequency_query,c.output_frequencies_query,
            c.advanced_output_frequency_query,c.advanced_output_frequencies_query,c.enabled_eye_query]
    for _ in range(200):
        identity=rng.randrange(1,2**32)
        for fn in simple:compare('commands',fn,identity)
        compare('commands',protocol_upgrade_request,identity);compare('commands',authorization_challenge_request,identity)
        compare('commands',ppu_challenge,identity,rng.randrange(2**32))
        compare('commands',c.advanced_output_frequency_set,identity,rng.randrange(2**32),rng.randrange(2**32))
        compare('commands',c.feature_lock,identity,rng.randrange(2**32))
        compare('commands',c.enabled_eye_set,identity,rng.randrange(1,4))
        compare('commands',c.output_frequency_set,identity,rng.uniform(.01,32767))
        for dimension in (2,3):
            point=tuple(rng.uniform(-2**21,2**21-1) for _ in range(dimension))
            for discard in (True,False):compare('commands',c.calibration_point,identity,point,discard=discard,eyes=rng.randrange(1,4))
            if dimension==2:compare('commands',c.calibration_point,identity,point,per_eye_results=True)
        for result in (True,False):compare('commands',c.calibration_compute,identity,per_eye_results=result)
        vectors=[rng.uniform(-100,100) for _ in range(6)]
        compare('commands',c.lens_configuration,identity,vectors[:3],vectors[3:])
        compare('commands',c.calibration_apply,identity,rng.randbytes(rng.randrange(1,1024)))
        stream=rng.choice(c.EYE_STREAM_IDS);fields=rng.sample(range(1024),rng.randrange(257))
        compare('commands',c.stream_subscribe,identity,stream,fields=fields)
        compare('commands',c.stream_unsubscribe,identity,stream);compare('commands',c.stream_columns_query,identity,stream)
        compare('numeric',c.lens_vectors_from_ipd,rng.uniform(-.1,.1));compare('numeric',c.calibration_point_from_htc,vectors[:3])
        challenge=uint(rng.randrange(2**32))+uint(rng.randrange(2**32))+blob(rng.randbytes(rng.randrange(4097)))
        compare('authorization',ppu_authorization,identity,challenge)
        for profile in ('revision','platform-service'):
            compare('authorization',authorization_response,Packet(0,0x52,identity,1900,challenge,b'\0\0'),identity,response_profile=profile)
            unit=b''.join(blob(rng.randbytes(rng.randrange(260)).hex().encode(),20) for _ in range(4))
            compare('replies',decode_unit_information,unit,response_profile=profile)
        compare('replies',decode_ppu_state,b''.join(uint(rng.randrange(2**32)) for _ in range(3)))
        compare('replies',negotiated_protocol,Packet(0,0x52,identity,1000,uint(65544),b'\0\0'),response_profile='platform-service')
        choices=[(1610,typed(3,struct.pack('>i',rng.randrange(-2**31,2**31)))),(3170,uint(rng.randrange(6))),(1650,pair(rng.randrange(2**32),rng.randrange(2**32)))]
        pairs=[(rng.randrange(2**32),rng.randrange(2**32)) for _ in range(rng.randrange(30))]
        choices.append((1670,uint(((len(pairs)+1)<<16)|0x100,5)+uint(99)+b''.join(pair(*p) for p in pairs)))
        values=[rng.randrange(-2**31,2**31) for _ in range(rng.randrange(30))]
        choices.append((1630,typed(0x18,struct.pack('>I',len(values))+b''.join(struct.pack('>i',v) for v in values))))
        for opcode in (1200,1210):
            rows=[]
            for _ in range(rng.randrange(10)):
                rows.append(uint(0x41389 if opcode==1200 else 0x51388,5)+uint(rng.choice([0x505,0x503,0xffffffff]))+
                    blob(rng.randbytes(rng.randrange(140)),20)+blob(rng.randbytes(rng.randrange(140)),20)+uint(rng.randrange(2**32))+
                    (uint(rng.randrange(2**32)) if opcode==1210 else b''))
            choices.append((opcode,uint(((len(rows)+1)<<16)|0x100,5)+uint(99)+b''.join(rows)))
        for opcode,data in choices:
            compare('replies',decode_device_property,response(opcode,data))
            for bad in (data[:-1],data+b'\0',b'\xff'+data[1:]):compare('malformed',decode_device_property,response(opcode,bad))
        compare('replies',decode_output_frequency_notification,choices[0][1],opcode=1640)
        compare('replies',decode_output_frequency_notification,choices[2][1],opcode=1680)
        props=field(0,rng.randbytes(160))+field(1,b'true')+field(8,rng.randbytes(90))+field(5,b'false')+field(0,b'last')
        compare('replies',decode_tracker_properties,response(1330,props))
        state=field(1,b'true')+field(3,b'false')+field(8,b'true')+field(7,rng.choice([b'-0xffffffff',b'078',b'0xfffffffff',b'+0x67z',b'\t42']))
        compare('replies',decode_tracker_state,response(1490,state))
        decoded=decode_tracker_state(response(1490,state),backend='python')
        compare('state_records',tracker_runtime_record,decoded,rng.randbytes(48))
        for op,body in [(1010,b''),(1032,uint(rng.randrange(2**32))),(1071,uint(rng.randrange(2**32))),(1100,blob(rng.randbytes(rng.randrange(1000))))]:
            compare('replies',decode_calibration_result,CalibrationReply(identity,op,0,body))
            compare('replies',decode_calibration_result,CalibrationReply(identity,op,17,b'bad'))
            compare('malformed',decode_calibration_result,CalibrationReply(identity,op,0,body+b'\0'))
    for value in (False,True,-2**21,2**21,float('nan'),float('inf'),1e50,-0.,0.,2**-149):
        compare('commands',c.calibration_point,1,(value,0))
        compare('commands',c.output_frequency_set,1,value)
        compare('numeric',c.lens_vectors_from_ipd,value)
    for text in ('', '  -1garbage','+0Xffffffff','-4294967296','0x','00','08','9'*119,'\v-00077','1\0'):
        compare('numeric',parse_tracker_uint32,text)
    original={}
    if service:
        enabled=gc.isenabled();gc.disable()
        try:
            with patch.dict(os.environ,SRANIPAL_LINUX_WIRE='rust'):
                for name in ('tobii_calibration','tobii_protocol','device_properties','advanced_frequency','stream_catalog','tracker_properties','tracker_state'):
                    original[name]=importlib.import_module('verify_'+name).verify(service)
                from verify_ppu_startup import verify as ppu
                original['ppu_startup']=ppu(service,camera=camera)
                if camera:
                    from verify_ipd_lens_conversion import verify as ipd
                    original['ipd_lens']=ipd(camera)
                if module:
                    from verify_htc_calibration_point import verify as htc
                    original['htc_calibration_point']=htc(module)
        finally:
            if enabled:gc.enable()
    return dict(rust_library_sha256=hashlib.sha256(default_library().read_bytes()).hexdigest(),seed=0x20261122,
        differential_cases=counts,original_oracles=original,device_commands_transmitted=0,
        limits=['Native codecs do not replace Python session/version-gating/authorization policy, calibration transactions, persistence or hardware I/O.',
                'Original comparisons isolate instructions with transport, callbacks and OS services stubbed.',
                'No physical calibration accuracy, live Rust startup/reconnect or throughput is established.'])

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('service','camera','module'):p.add_argument('--'+name,type=Path)
    p.add_argument('--output',type=Path,required=True);a=p.parse_args();result=verify(a.service,a.camera,a.module)
    a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps({'cases':result['differential_cases'],'original_oracles':list(result['original_oracles'])}))
