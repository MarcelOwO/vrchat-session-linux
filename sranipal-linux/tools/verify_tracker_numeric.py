#!/usr/bin/env python3
"""Compare numeric tracker-state conversion with its original CRT parser."""
import argparse,hashlib,json,random,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX,UC_X86_REG_ECX
from sranipal_linux.tracker_state import parse_tracker_uint32

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
def verify(path):
    data=Path(path).read_bytes();digest=hashlib.sha256(data).hexdigest()
    if digest!=EXPECTED:raise ValueError('Unexpected platform service')
    pe=pefile.PE(data=data);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
    memory,stack,stop=0x20000000,0x30000000,0x40000000
    for addr in (memory,stack,stop):uc.mem_map(addr,0x10000)
    def hook(machine,address,size,user):
        if address not in (0x5d4f69,0x5dc4e2,0x5ddb61):return
        sp=machine.reg_read(UC_X86_REG_ESP);pop=0
        if address==0x5d4f69:
            machine.mem_write(machine.reg_read(UC_X86_REG_ECX),bytes(16));pop=4
        elif address==0x5dc4e2:
            char=struct.unpack('<I',machine.mem_read(sp+4,4))[0]
            machine.reg_write(UC_X86_REG_EAX,int(char in (9,10,11,12,13,32)))
        else:machine.reg_write(UC_X86_REG_EAX,memory+0x8000)
        machine.reg_write(UC_X86_REG_EIP,struct.unpack('<I',machine.mem_read(sp,4))[0]);machine.reg_write(UC_X86_REG_ESP,sp+4+pop)
    uc.hook_add(UC_HOOK_CODE,hook);rng=random.Random(1497)
    cases=['',' ','0','-0','+0','-1','4294967295','4294967296','-4294967295','-4294967296','2147483648','077','09','0x','0Xff','0b11','  -0x12tail','123tail','--1','+ 1']
    for _ in range(500):
        n=rng.randrange(2**48);base_choice=rng.randrange(3)
        value=str(n) if base_choice==0 else hex(n) if base_choice==1 else '0'+format(n,'o')
        cases.append(rng.choice(('',' ','\t'))+rng.choice(('','+','-'))+value+rng.choice(('','junk',' xyz')))
    for text in cases:
        uc.mem_write(memory,text.encode('ascii')+b'\0');sp=stack+0x8000
        uc.mem_write(sp,struct.pack('<4I',stop,memory,0,0));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x5dd825,stop,count=20000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop:raise AssertionError('Numeric parser did not return')
        actual=uc.reg_read(UC_X86_REG_EAX)&0xffffffff
        if actual!=parse_tracker_uint32(text):raise AssertionError((text,actual,parse_tracker_uint32(text)))
    return {'sha256':digest,'cases':len(cases),'source':'0x5dd825 and its original numeric parser','scope':'ASCII C-locale whitespace and locale/errno storage mocked; numeric instructions original; no device','hardware_accessed':False}
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('executable');p.add_argument('--output',required=True)
    a=p.parse_args();result=verify(a.executable);Path(a.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
