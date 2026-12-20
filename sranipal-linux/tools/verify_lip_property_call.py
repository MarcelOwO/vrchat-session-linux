#!/usr/bin/env python3
"""Compare lower-level camera property calls with isolated Windows instructions."""
import argparse,hashlib,json,random,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8,UC_X86_REG_R9,UC_X86_REG_RSP,UC_X86_REG_RIP
from sranipal_linux.lip_property_call import call_property_with_retry,property_header

EXPECTED='9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77'

def verify(path):
    blob=Path(path).read_bytes();digest=hashlib.sha256(blob).hexdigest()
    if digest!=EXPECTED:raise ValueError('Unexpected facial camera DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;rng=random.Random(6492);cases=0
    for direction,start in (('set',0x49c0),('get',0x4aa0)):
        for scenario in range(100):
            n=rng.randrange(18,256);node=rng.randrange(2**32);buffer=rng.randbytes(n)
            statuses=[(-2147467259 if scenario%4==0 else rng.choice((0,1,-2147467259))) for _ in range(12)]
            mutations=[rng.randbytes(n) for _ in range(12)]
            i=[0];waits=[]
            def operation(header,data):
                index=i[0];i[0]+=1
                return statuses[index],mutations[index]
            expected=call_property_with_retry(direction,node,buffer,operation,waits.append)
            uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
            stack,heap,stub=0x20000000,0x30000000,0x40000000
            for address in (stack,heap,stub):uc.mem_map(address,0x10000)
            uc.mem_write(base+0xc818,struct.pack('<Q',heap));uc.mem_write(base+0xc810,struct.pack('<I',node));uc.mem_write(base+0xc824,struct.pack('<I',n))
            uc.mem_write(heap,struct.pack('<Q',heap+0x100));uc.mem_write(heap+0x118,struct.pack('<Q',stub))
            uc.mem_write(base+0x8068,struct.pack('<Q',stub+0x100));uc.mem_write(heap+0x1000,buffer)
            uc.mem_write(stack+0x8000,struct.pack('<Q',stub+0x200));uc.reg_write(UC_X86_REG_RSP,stack+0x8000);uc.reg_write(UC_X86_REG_RCX,heap+0x1000)
            calls=[];sleep=[]
            def hook(machine,address,size,user):
                if address not in (stub,stub+0x100):return
                if address==stub:
                    idx=len(calls);header=machine.reg_read(UC_X86_REG_RDX);data=machine.reg_read(UC_X86_REG_R9)
                    if bytes(machine.mem_read(header,28))!=property_header(direction,node)[:28] or machine.reg_read(UC_X86_REG_R8)!=32:
                        raise AssertionError('Property descriptor mismatch')
                    sp=machine.reg_read(UC_X86_REG_RSP)
                    if struct.unpack('<I',machine.mem_read(sp+0x28,4))[0]!=n:raise AssertionError('Report length mismatch')
                    calls.append(bytes(machine.mem_read(data,n)));machine.mem_write(data,mutations[idx]);machine.reg_write(UC_X86_REG_RAX,statuses[idx]&0xffffffff)
                else:
                    if machine.reg_read(UC_X86_REG_RCX)!=1:raise AssertionError('Unexpected sleep')
                    sleep.append(.001)
                sp=machine.reg_read(UC_X86_REG_RSP);machine.reg_write(UC_X86_REG_RIP,struct.unpack('<Q',machine.mem_read(sp,8))[0]);machine.reg_write(UC_X86_REG_RSP,sp+8)
            uc.hook_add(UC_HOOK_CODE,hook);uc.emu_start(base+start,stub+0x200,count=3000)
            if uc.reg_read(UC_X86_REG_RIP)!=stub+0x200:raise AssertionError('Unexpected helper control flow')
            actual=(uc.reg_read(UC_X86_REG_RAX)&0xffffffff,bytes(uc.mem_read(heap+0x1000,n)),len(calls),sleep)
            if actual!=(expected.status&0xffffffff,expected.buffer,expected.attempts,waits):raise AssertionError('Property call mismatch')
            cases+=1
    return {'sha256':digest,'cases':cases,'ranges':['0x1800049c0..0x180004a9d','0x180004aa0..0x180004b7d'],
            'scope':'Original helper instructions with mocked COM method and Sleep; uninitialized property padding excluded',
            'hardware_accessed':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.dll);Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
