#!/usr/bin/env python3
"""Check ctrl1 USB setup and timestamp result against isolated service code."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
from sranipal_linux.time_sync import tracker_clock_setup,parse_ctrl1_clock_response

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
    from unicorn.x86_const import UC_X86_REG_EAX,UC_X86_REG_ESP,UC_X86_REG_EIP
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong service artifact')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    stack=0x30000000;memory=0x20000000;stop=0x40000000
    uc.mem_map(stack,0x10000);uc.mem_map(memory,0x10000);uc.mem_map(stop,0x1000)
    seen=[];reply=[0];error=[False]
    def hook(uc,address,size,_):
        if address==0x409720:
            sp=uc.reg_read(UC_X86_REG_ESP)
            ret,handle,setup,out=struct.unpack('<4I',uc.mem_read(sp,16))
            request_type,request,value,index,length,data=struct.unpack('<BBHHHI',uc.mem_read(setup,12))
            seen.append((handle,request_type,request,value,index,length,data))
            if not error[0]:uc.mem_write(data,struct.pack('<Q',reply[0]))
            uc.reg_write(UC_X86_REG_EAX,7 if error[0] else 0)
            uc.reg_write(UC_X86_REG_ESP,sp+4);uc.reg_write(UC_X86_REG_EIP,ret)
        elif address==0x5cfdaa:
            sp=uc.reg_read(UC_X86_REG_ESP)
            ret=struct.unpack('<I',uc.mem_read(sp,4))[0]
            uc.reg_write(UC_X86_REG_ESP,sp+4);uc.reg_write(UC_X86_REG_EIP,ret)
    uc.hook_add(UC_HOOK_CODE,hook)
    rng=random.Random(0x40be80)
    for case in range(201):
        reply[0]=rng.randrange(2**64);error[0]=case==200
        seen.clear();uc.mem_write(memory,b'\xa5'*16)
        sp=stack+0xff00
        uc.mem_write(sp,struct.pack('<4I',stop,0xabcde,1,memory))
        uc.reg_write(UC_X86_REG_ESP,sp);uc.emu_start(0x40be80,stop,count=10000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop:raise AssertionError('Service function did not return')
        if len(seen)!=1 or seen[0][:6]!=(0xabcde,*tracker_clock_setup('ctrl1')) or seen[0][6]!=memory:
            raise AssertionError(f'Unexpected control setup: {seen}')
        if uc.reg_read(UC_X86_REG_EAX)&255 != (0 if error[0] else 1):raise AssertionError('Success result mismatch')
        if not error[0] and struct.unpack('<Q',uc.mem_read(memory,8))[0]!=parse_ctrl1_clock_response(struct.pack('<Q',reply[0])):raise AssertionError('Timestamp mismatch')
        if error[0] and bytes(uc.mem_read(memory,8))!=b'\xa5'*8:raise AssertionError('Failure modified output')
    return {'service_sha256':EXPECTED,'successful_cases':200,'failed_cases':1,
            'setup':[193,70,1,0,8], 'all_setups_and_results_match':True,
            'method':'Original ctrl1 function instructions with USB and stack-cookie functions stubbed',
            'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable',type=Path);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();result=verify(args.executable)
    args.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
