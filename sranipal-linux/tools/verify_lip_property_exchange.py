#!/usr/bin/env python3
"""Compare the outer camera property exchange with isolated source code."""
import argparse,hashlib,json,random,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RIP,UC_X86_REG_RAX,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8
from sranipal_linux.lip_camera_exchange import camera_property_exchange

EXPECTED='9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77'

def verify(path):
    blob=Path(path).read_bytes();digest=hashlib.sha256(blob).hexdigest()
    if digest!=EXPECTED:raise ValueError('Unexpected facial camera DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;rng=random.Random(1978)
    count=0
    for scenario in range(100):
        n=64;request=rng.randbytes(n)
        writes=[(1 if scenario%4==0 else rng.choice((0,1))) for _ in range(12)]
        reads=[]
        for i in range(144):
            status=1 if scenario%5==0 else rng.choice((0,1))
            raw=bytearray(rng.randbytes(n));raw[0]=0x56 if scenario%3==0 or rng.randrange(3)==0 else 0
            reads.append((status,bytes(raw)))
        def run_model():
            wi=iter(writes);ri=iter(reads);waits=[]
            result=camera_property_exchange(request,lambda _:next(wi),lambda _:next(ri),waits.append)
            return result,waits
        expected,waits=run_model();uc=Uc(UC_ARCH_X86,UC_MODE_64)
        uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
        stack,heap,stubs=0x20000000,0x30000000,0x40000000
        for addr in (stack,heap,stubs):uc.mem_map(addr,0x10000)
        for slot,addr in ((0x81f0,stubs),(0x81e8,stubs+0x100),(0x8068,stubs+0x200)):
            uc.mem_write(base+slot,struct.pack('<Q',addr))
        uc.mem_write(base+0xc824,struct.pack('<I',n));uc.mem_write(heap+0x1000,request)
        uc.mem_write(stack+0x8000,struct.pack('<Q',stubs+0x300));uc.reg_write(UC_X86_REG_RSP,stack+0x8000)
        uc.reg_write(UC_X86_REG_RCX,heap+0x1000)
        wi=iter(writes);ri=iter(reads);actual={'writes':0,'reads':0,'waits':0}
        def hook(machine,address,size,user):
            if address==stubs+0x300:machine.emu_stop();return
            if address not in (base+0x49c0,base+0x4aa0,base+0x7828,base+0x79a6,stubs,stubs+0x100,stubs+0x200):return
            rcx=machine.reg_read(UC_X86_REG_RCX);rdx=machine.reg_read(UC_X86_REG_RDX);r8=machine.reg_read(UC_X86_REG_R8)
            if address==base+0x49c0:
                actual['writes']+=1;machine.reg_write(UC_X86_REG_RAX,next(wi))
            elif address==base+0x4aa0:
                status,data=next(ri);actual['reads']+=1;machine.mem_write(rcx,data);machine.reg_write(UC_X86_REG_RAX,status)
            elif address==base+0x7828:machine.mem_write(rcx,bytes([rdx&255])*r8)
            elif address==base+0x79a6:machine.mem_write(rcx,bytes(machine.mem_read(rdx,r8)))
            elif address==stubs:machine.reg_write(UC_X86_REG_RAX,heap+0x2000)
            elif address==stubs+0x200:
                if rcx!=1:raise AssertionError('Unexpected sleep interval')
                actual['waits']+=1
            sp=machine.reg_read(UC_X86_REG_RSP)
            machine.reg_write(UC_X86_REG_RIP,struct.unpack('<Q',machine.mem_read(sp,8))[0]);machine.reg_write(UC_X86_REG_RSP,sp+8)
        uc.hook_add(UC_HOOK_CODE,hook);uc.emu_start(base+0x4b80,stubs+0x300,count=50000)
        if uc.reg_read(UC_X86_REG_RIP)!=stubs+0x300:raise AssertionError('Source did not return')
        if (uc.reg_read(UC_X86_REG_RAX)&0xffffffff,bytes(uc.mem_read(heap+0x1000,n)),actual['writes'],actual['reads'],actual['waits']) != (expected.status,expected.buffer,expected.write_calls,expected.read_calls,len(waits)):
            raise AssertionError(f'Exchange mismatch in case {scenario}')
        count+=1
    return {'sha256':digest,'cases':count,'range':'0x180004b80..0x180004c76',
            'scope':'Mocked lower-level retry helpers, allocation, copy and sleep; no physical transport or device',
            'hardware_accessed':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.dll);Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
