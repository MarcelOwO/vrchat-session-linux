#!/usr/bin/env python3
"""Verify named tracker-state getters using original presence/value checks."""
import argparse,hashlib,json,random,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX,UC_X86_REG_ECX,UC_X86_REG_EDX,UC_X86_REG_EFLAGS
from sranipal_linux.tracker_state import observations_from_tracker_record

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
GETTERS=(('power_save_active',0x623bf0,0x623c33,0x623c9a,0x623cad,0x6d7b04,b'get_power_save_active_state\0'),
         ('device_paused',0x6296f0,0x629720,0x629787,0x62979e,0x6d8cac,b'device_get_paused_state\0'),
         ('calibration_active',0x62bbc0,0x62bbf0,0x62bc57,0x62bc6e,0x6d9340,b'get_calibration_active_state\0'))
def verify(path):
    raw=Path(path).read_bytes();digest=hashlib.sha256(raw).hexdigest()
    if digest!=EXPECTED:raise ValueError('Unexpected service')
    pe=pefile.PE(data=raw);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
    memory,stack,stub=0x20000000,0x30000000,0x40000000
    uc.mem_map(memory,0x40000);uc.mem_map(stack,0x10000);uc.mem_map(stub,0x1000)
    uc.mem_write(memory+0x1c150,struct.pack('<I',memory+0x20000))
    uc.mem_write(memory+0x20000,struct.pack('<I',memory+0x21000));uc.mem_write(memory+0x21014,struct.pack('<I',stub))
    current=[bytes(48)]
    def hook(machine,address,size,user):
        if address!=stub:return
        sp=machine.reg_read(UC_X86_REG_ESP);target=struct.unpack('<I',machine.mem_read(sp+4,4))[0]
        machine.mem_write(target,current[0]);machine.reg_write(UC_X86_REG_EAX,0)
        machine.reg_write(UC_X86_REG_EIP,struct.unpack('<I',machine.mem_read(sp,4))[0]);machine.reg_write(UC_X86_REG_ESP,sp+8)
    uc.hook_add(UC_HOOK_CODE,hook);rng=random.Random(1493);count=0
    for name,entry,presence,read,end,string_address,literal in GETTERS:
        if pe.get_data(string_address-base,len(literal))!=literal:raise AssertionError('Getter string changed')
        for case in range(100):
            record=bytearray(rng.randbytes(48))
            for offset in (0,16,32):struct.pack_into('<II',record,offset,rng.choice((0,1,2,0xffffffff)),rng.choice((0,1,2)))
            current[0]=bytes(record);expected=getattr(observations_from_tracker_record(current[0]),name)
            sp=stack+0xf000;output=memory+0x30000
            uc.mem_write(sp,struct.pack('<II',stub+0x100,output));uc.reg_write(UC_X86_REG_ESP,sp)
            uc.reg_write(UC_X86_REG_ECX,memory+0x22000);uc.reg_write(UC_X86_REG_EDX,memory)
            uc.emu_start(entry,presence,count=1000)
            if uc.reg_read(UC_X86_REG_EIP)!=presence:raise AssertionError('Getter did not reach presence check')
            absent=bool(uc.reg_read(UC_X86_REG_EFLAGS)&0x40)
            if absent!=(expected is None):raise AssertionError('Presence mismatch')
            if not absent:
                uc.mem_write(output,b'\x55'*4);uc.emu_start(read,end,count=100)
                if uc.reg_read(UC_X86_REG_EIP)!=end or struct.unpack('<I',uc.mem_read(output,4))[0]!=int(expected):raise AssertionError('Getter value mismatch')
            count+=1
    return {'sha256':digest,'cases':count,'field_names':{'1':'power_save_active','3':'device_paused','8':'calibration_active'},
            'scope':'Getter entry through presence and value checks; tracker method mocked; missing-field logging/error paths and hardware not executed', 'hardware_accessed':False}
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('executable');p.add_argument('--output',required=True)
    a=p.parse_args();r=verify(a.executable);Path(a.output).write_text(json.dumps(r,indent=2)+'\n');print(json.dumps(r,indent=2))
