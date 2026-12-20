#!/usr/bin/env python3
"""Offline USB identity/startup comparison. Never opens a device."""
import argparse,gc,hashlib,importlib,json,os,random,struct
from pathlib import Path
from unittest.mock import patch
from sranipal_linux.eye_device_info import parse_device_info
from sranipal_linux.usb_records import info_request,control_setup,validate_descriptor,connection_topology
from sranipal_linux.usb_startup import UsbStartup
from sranipal_linux.rust_library import default_library

def outcome(fn,*args,**kwargs):
    try:
        value=fn(*args,**kwargs)
        return ('ok',tuple(value.items()) if isinstance(value,dict) else value)
    except (ValueError,TypeError):return ('invalid',)
    except RuntimeError:return ('state',)

def response(data):return bytes(20)+struct.pack('<I',len(data))+data

def verify(service=None):
    rng=random.Random(0x20261125)
    counts={'metadata':0,'mutated_metadata':0,'identity_records':0,'setups':0,'state_operations':0,'rejected_state_operations':0}
    def compare(category,fn,*args,**kwargs):
        a=outcome(fn,*args,backend='python',**kwargs);b=outcome(fn,*args,backend='rust',**kwargs)
        assert a==b,(fn.__name__,args,kwargs,a,b);counts[category]+=1
    core=[b'/hw/platformtype=VR4U2P2',b'/fw/fwversion=2.41.0-942e3e4',b'/fw/t2serverversion=3.4.0-ee6bcb43']
    for _ in range(2000):
        rows=core.copy();rng.shuffle(rows)
        rows+=rng.sample([b'header',b'/vendor/extra=\xff',b'/vendor/other=A=B',b'/fw/upgradeprotocolversion=1',
                          b'/fw/upgradeprotocolversion=type=1',b'/fw/upgradeprotocolversion=',b'/fw/upgradeprotocolversion=a\0b',
                          b'/hw/platformtype=OTHER',b'/fw/fwversion=other',b'',b'\xff=\0',b'/extra=\x1f'],rng.randrange(5))
        if rng.randrange(8)==0:rows.pop(rng.randrange(len(rows)))
        separator=rng.choice((b'\n',b'\n',b'\r\n',b'\r',b'\v',b'\f',b'\x1c',b'\x1d',b'\x1e',b'\x1f'))
        payload=separator.join(rows)+separator;data=response(payload)
        for profile in ('platform-service','revision'):
            compare('metadata',parse_device_info,data,response_profile=profile)
            compare('metadata',parse_device_info,data+b'ignored\xff',response_profile=profile)
            bad=bytearray(data);bad[rng.randrange(len(bad))]^=rng.randrange(1,256)
            for mutated in (bytes(bad),data[:-1],data[:20]+struct.pack('<I',2**32-1)+data[24:]):
                compare('mutated_metadata',parse_device_info,mutated,response_profile=profile)
    for size in (0,23,24,512,513):
        for profile in ('platform-service','revision'):
            compare('metadata',parse_device_info,bytes(size),response_profile=profile)
    for _ in range(2000):
        descriptor=bytearray(rng.randbytes(18));descriptor[:2]=b'\x12\x01';struct.pack_into('<HH',descriptor,8,0x2104,0x020f)
        if rng.randrange(2):descriptor[rng.randrange(18)]^=rng.randrange(1,256)
        compare('identity_records',validate_descriptor,bytes(descriptor))
        info=struct.pack('<IIIIB7s',rng.choice((0,18,24,2**32-1)),rng.choice((0,1,2**32-1)),0,0,rng.randrange(10),rng.randbytes(7))
        compare('identity_records',connection_topology,info)
    compare('setups',info_request)
    for kind in range(6):
        for channel in (-1,0,1,11,12,True):compare('setups',control_setup,kind,channel)
    for _ in range(100):
        a=UsbStartup(backend='python');b=UsbStartup(backend='rust')
        try:
            operations=[(2,0,0),(3,0,0),(4,0,0),(5,0,rng.choice((2,3)))]
            for i in range(12):operations.extend([(7,i,1),(8,i,1),(7,i,0),(8,i,0)])
            operations += [(rng.randrange(11),rng.randrange(14),rng.randrange(5)) for _ in range(100)]
            for args in operations:
                expected=outcome(a._step,*args);actual=outcome(b._step,*args)
                assert expected==actual,(args,expected,actual)
                assert a.snapshot()==b.snapshot()
                counts['state_operations']+=1;counts['rejected_state_operations']+=expected[0]!='ok'
        finally:a.close();b.close()
    original={};enabled=gc.isenabled();gc.disable()
    try:
        if service is not None:
            with patch.dict(os.environ,{'SRANIPAL_LINUX_WIRE':'rust'}):
                for name in ('eye_device_info','device_info_query'):
                    original[name]=importlib.import_module('verify_'+name).verify(service)
    finally:
        if enabled:gc.enable()
    return {'seed':0x20261125,'rust_library_sha256':hashlib.sha256(default_library().read_bytes()).hexdigest(),
            'differential_cases':counts,'original_oracles':original,'device_commands_sent':0,
            'scope':'Native metadata/identity/control records and one-attempt startup state integrated with existing Python USB transport',
            'limitations':['Original instruction comparisons cover selected valid metadata and firmware gate paths; malformed-input rejection is the existing Linux bounded policy.',
                           'One-attempt state is the Linux transport policy, not a full original Windows worker reconstruction.',
                           'File opening, ioctl/poll, asynchronous URB buffers, device lifetime and actual transfer submission remain Python.',
                           'No physical headset, reconnect, native USB throughput or optical validation.']}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--service',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=verify(a.service);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
