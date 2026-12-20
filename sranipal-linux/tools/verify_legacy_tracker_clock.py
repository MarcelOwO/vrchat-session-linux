#!/usr/bin/env python3
"""Compare legacy clock request and conversion to original service code."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
from sranipal_linux.time_sync import legacy_clock_request,parse_legacy_clock_response,tracker_clock_setup

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
    from unicorn.x86_const import UC_X86_REG_EAX,UC_X86_REG_ESP,UC_X86_REG_EIP
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong service artifact')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
    stack=0x30000000;memory=0x20000000;stop=0x40000000
    uc.mem_map(stack,0x10000);uc.mem_map(memory,0x10000);uc.mem_map(stop,0x1000)
    seen=[];reply=[b''];failed_call=[0]
    def hook(uc,address,size,_):
        if address==0x409720:
            sp=uc.reg_read(UC_X86_REG_ESP)
            ret,handle,setup,out=struct.unpack('<4I',uc.mem_read(sp,16))
            typ,req,value,index,length,data=struct.unpack('<BBHHHI',uc.mem_read(setup,12))
            seen.append((handle,typ,req,value,index,length,bytes(uc.mem_read(data,length))))
            fail=len(seen)==failed_call[0]
            if not fail and typ==0xc1:uc.mem_write(data,reply[0])
            uc.reg_write(UC_X86_REG_EAX,7 if fail else 0)
            uc.reg_write(UC_X86_REG_ESP,sp+4);uc.reg_write(UC_X86_REG_EIP,ret)
        elif address==0x5cfdaa:
            sp=uc.reg_read(UC_X86_REG_ESP);ret=struct.unpack('<I',uc.mem_read(sp,4))[0]
            uc.reg_write(UC_X86_REG_ESP,sp+4);uc.reg_write(UC_X86_REG_EIP,ret)
    uc.hook_add(UC_HOOK_CODE,hook)
    rng=random.Random(0x40bf00)
    for case in range(1002):
        reply[0]=rng.randbytes(22);failed_call[0]=1 if case==1000 else 2 if case==1001 else 0
        seen.clear();uc.mem_write(memory,b'\xa5'*16)
        sp=stack+0xff00;uc.mem_write(sp,struct.pack('<4I',stop,0xabcde,0,memory))
        uc.reg_write(UC_X86_REG_ESP,sp);uc.emu_start(0x40be80,stop,count=10000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop:raise AssertionError('Function did not return')
        if seen[0]!=(0xabcde,*tracker_clock_setup('legacy-out'),legacy_clock_request()):raise AssertionError(f'Unexpected OUT: {seen[0]}')
        if len(seen)!=(1 if failed_call[0]==1 else 2):raise AssertionError('Wrong transfer count')
        if len(seen)==2 and seen[1][:6]!=(0xabcde,*tracker_clock_setup('legacy-in')):raise AssertionError('Unexpected IN')
        if uc.reg_read(UC_X86_REG_EAX)&255 != (0 if failed_call[0] else 1):raise AssertionError('Success status differs')
        actual=bytes(uc.mem_read(memory,8))
        if failed_call[0]:
            if actual!=b'\xa5'*8:raise AssertionError('Failure modified output')
        elif struct.unpack('<Q',actual)[0]!=parse_legacy_clock_response(reply[0]):raise AssertionError('Timestamp conversion differs')
    return {'service_sha256':EXPECTED,'successful_cases':1000,'failed_cases':2,
            'all_setups_payloads_and_results_match':True,
            'method':'Original service legacy clock instructions with USB and stack-cookie functions stubbed',
            'hardware_verified':False,'device_commands_transmitted':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('executable',type=Path)
    parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    result=verify(args.executable);args.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
