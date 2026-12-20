#!/usr/bin/env python3
"""Execute original 3220 event parsing and verify its profile ID conversion."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EAX,UC_X86_REG_ECX
from sranipal_linux.calibration_profile_event import decode_calibration_profile_event

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected platform service')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;image=pe.get_memory_mapped_image()
    if struct.unpack_from('<I',image,0x61db2c-base+13*4)[0]!=0x61d83e:
        raise AssertionError('Profile event consumer changed')
    if image[0x61d83e-base:0x61d847-base]!=bytes.fromhex('8b4708898694c10100'):
        raise AssertionError('Profile ID assignment changed')
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(len(image)+4095)&~4095);uc.mem_write(base,image)
    ctx,obj,buffer,payload,stack,stop=0x20000000,0x20001000,0x20002000,0x20010000,0x30000000,0x40000000
    uc.mem_map(ctx,0x20000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    rng=random.Random(3220);values=[0,1,0xffffffff]+[rng.randrange(2**32) for _ in range(100)]
    for value in values:
        packet=struct.pack('>BII',2,4,value)
        uc.mem_write(ctx,bytes(0x1000));uc.mem_write(obj,bytes(0x100));uc.mem_write(buffer,bytes(0x6000))
        uc.mem_write(payload,packet);uc.mem_write(ctx+0x438,struct.pack('<I',len(packet)))
        uc.mem_write(ctx+0x440,struct.pack('<II',0,payload));uc.mem_write(ctx+0x454,struct.pack('<I',3220))
        uc.mem_write(ctx+0x470,struct.pack('<II',buffer,0x6000))
        sp=stack+0xff00;uc.mem_write(sp,struct.pack('<III',stop,ctx,obj));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x4152f0,stop,count=100000)
        if uc.reg_read(UC_X86_REG_EAX)!=0:raise AssertionError('Original parser failed')
        event_type,count,pointer=struct.unpack('<III',uc.mem_read(obj+12,12))
        field,_,result=struct.unpack('<III',uc.mem_read(pointer,12))
        if (event_type,count,field,result)!=(17,1,1,decode_calibration_profile_event(packet)):
            raise AssertionError('Original profile notification differs')
        uc.mem_write(obj+0x14,struct.pack('<I',pointer));uc.reg_write(UC_X86_REG_ECX,obj)
        uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x641bf4,0x641c74,count=100)
        if struct.unpack('<III',uc.mem_read(sp+8,12))!=(13,4,value):
            raise AssertionError('Original profile notification conversion differs')
    return {'service_sha256':EXPECTED,'opcode':3220,'schema_field_id':49,
            'source_parser_event_type':17,'internal_notification_type':13,
            'profile_id_assigned_at':'0x61d841','values':len(values),
            'parser_and_conversion_executed':True,'hardware_verified':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.service)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
