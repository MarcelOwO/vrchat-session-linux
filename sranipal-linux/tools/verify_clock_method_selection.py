#!/usr/bin/env python3
"""Execute the original clock-capability selection block offline."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EAX,UC_X86_REG_EBP,UC_X86_REG_ESP,UC_X86_REG_ESI,UC_X86_REG_EIP

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected service executable')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;image=pe.get_memory_mapped_image()
    call=image[0x40ae26-base:0x40ae2b-base]
    if call[0]!=0xe8 or 0x40ae2b+struct.unpack('<i',call[1:])[0]!=0x40be80:
        raise AssertionError('Clock probe call changed')
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(len(image)+4095)&~4095);uc.mem_write(base,image)
    state,stack=0x20000000,0x30000000
    uc.mem_map(state,0x20000);uc.mem_map(stack,0x10000)
    def hook(machine,address,size,_):
        if address==0x40a730:
            sp=machine.reg_read(UC_X86_REG_ESP);ret=struct.unpack('<I',machine.mem_read(sp,4))[0]
            machine.reg_write(UC_X86_REG_ESP,sp+4);machine.reg_write(UC_X86_REG_EIP,ret)
    uc.hook_add(UC_HOOK_CODE,hook)
    for probe_result in (0,1):
        bp=stack+0x9000;uc.mem_write(bp-0x808,struct.pack('<I',state+0x100))
        uc.mem_write(state+0x11154,struct.pack('<I',0xffffffff))
        uc.reg_write(UC_X86_REG_EBP,bp);uc.reg_write(UC_X86_REG_ESP,bp-0x1000)
        uc.reg_write(UC_X86_REG_ESI,state);uc.reg_write(UC_X86_REG_EAX,probe_result)
        uc.emu_start(0x40ae2e,0x40ae5d,count=100)
        selected=struct.unpack('<I',uc.mem_read(state+0x11154,4))[0]
        if selected!=probe_result:raise AssertionError('Original capability selection differs')
    return {'service_sha256':EXPECTED,'probe_function':'0x40be80',
            'selection_block':'0x40ae2e..0x40ae5d','successful_probe':'ctrl1',
            'failed_probe':'legacy','both_paths_executed':True,'hardware_verified':False,
            'hardware_commands_sent':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.service)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
