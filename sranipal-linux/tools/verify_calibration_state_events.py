#!/usr/bin/env python3
"""Check source calibration start/stop notifications without hardware I/O."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EAX

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected platform service')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;image=pe.get_memory_mapped_image()
    for index,target,write in ((0,0x61d7bb,'c7868cc1010001000000'),
                               (1,0x61d80d,'c7868cc1010000000000')):
        if struct.unpack_from('<I',image,0x61db2c-base+index*4)[0]!=target:
            raise AssertionError('Notification consumer changed')
        offset=(0x61d7c5 if index==0 else 0x61d817)-base
        if image[offset:offset+len(bytes.fromhex(write))]!=bytes.fromhex(write):
            raise AssertionError('Calibration active flag update changed')
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(len(image)+4095)&~4095);uc.mem_write(base,image)
    ctx,stack,stop=0x20000000,0x30000000,0x40000000
    uc.mem_map(ctx,0x10000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    for opcode,source_type,convert_address,internal_type,active in ((1040,1,0x641a45,0,1),(1050,2,0x641a62,1,0)):
        obj=ctx+0x1000;uc.mem_write(obj,bytes(32));uc.mem_write(ctx+0x454,struct.pack('<I',opcode))
        sp=stack+0xff00;uc.mem_write(sp,struct.pack('<III',stop,ctx,obj));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x4152f0,stop,count=100)
        if uc.reg_read(UC_X86_REG_EAX)!=0 or struct.unpack('<I',uc.mem_read(obj+12,4))[0]!=source_type:
            raise AssertionError('Source event parser mismatch')
        uc.reg_write(UC_X86_REG_ESP,sp);uc.emu_start(convert_address,0x641c74,count=100)
        if struct.unpack('<III',uc.mem_read(sp+8,12))!=(internal_type,2,active):
            raise AssertionError('Source notification conversion mismatch')
    return {'service_sha256':EXPECTED,'device_event_start':1040,'device_event_stop':1050,
            'source_parser_and_conversion_executed':True,'consumer_flag_writes_checked_statically':True,
            'delivery_order_and_hardware_verified':False,'hardware_commands_sent':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.service)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
