#!/usr/bin/env python3
"""Compare composed camera mode query with the original isolated call chain."""
import argparse,hashlib,json,random,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8,UC_X86_REG_R9,UC_X86_REG_RSP,UC_X86_REG_RIP
from sranipal_linux.lip_camera_exchange import query_camera_packing_with_property_operation
from sranipal_linux.lip_property_call import property_header

EXPECTED='9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77'

def verify(path):
    blob=Path(path).read_bytes();digest=hashlib.sha256(blob).hexdigest()
    if digest!=EXPECTED:raise ValueError('Unexpected facial camera DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;rng=random.Random(2909)
    for scenario in range(36):
        n=64;node=rng.randrange(2**32);response=bytearray(rng.randbytes(n));response[0]=0x56
        if scenario%4==0:response[0]=0
        response=bytes(response);fail_count=scenario%6
        def new_operation(log):
            def operation(header,buffer):
                log.append((header[:28],buffer))
                direction='get' if header[20]==1 else 'set'
                if len(log)<=fail_count:return 1,buffer
                return 0,response if direction=='get' else buffer
            return operation
        model_log=[];waits=[]
        result=query_camera_packing_with_property_operation(n,node,new_operation(model_log),waits.append)
        uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
        stack,heap,stubs=0x20000000,0x30000000,0x40000000
        for address in (stack,heap,stubs):uc.mem_map(address,0x20000)
        uc.mem_write(base+0xc818,struct.pack('<Q',heap));uc.mem_write(base+0xc810,struct.pack('<I',node))
        uc.mem_write(base+0xc824,struct.pack('<I',n));uc.mem_write(base+0xc820,struct.pack('<H',48))
        uc.mem_write(heap,struct.pack('<Q',heap+0x100));uc.mem_write(heap+0x118,struct.pack('<Q',stubs))
        for slot,addr in ((0x81f0,stubs+0x100),(0x81e8,stubs+0x200),(0x8068,stubs+0x300)):
            uc.mem_write(base+slot,struct.pack('<Q',addr))
        command=heap+0x1000;uc.mem_write(command,bytes.fromhex('a260040180181114')+bytes(56))
        uc.mem_write(stack+0x10000,struct.pack('<Q',stubs+0x400));uc.reg_write(UC_X86_REG_RSP,stack+0x10000);uc.reg_write(UC_X86_REG_R8,command)
        observed=[];sleep=[];op=new_operation(observed);alloc=[0]
        def hook(machine,address,size,user):
            if address not in (stubs,stubs+0x100,stubs+0x200,stubs+0x300,base+0x7828,base+0x79a6):return
            rcx=machine.reg_read(UC_X86_REG_RCX);rdx=machine.reg_read(UC_X86_REG_RDX);r8=machine.reg_read(UC_X86_REG_R8)
            if address==stubs:
                data=machine.reg_read(UC_X86_REG_R9);header=bytes(machine.mem_read(rdx,32))
                direction='get' if header[20]==1 else 'set'
                if header[:28]!=property_header(direction,node)[:28] or r8!=32:raise AssertionError('Property header mismatch')
                status,value=op(header,bytes(machine.mem_read(data,n)));machine.mem_write(data,value);machine.reg_write(UC_X86_REG_RAX,status)
            elif address==stubs+0x100:
                ptr=heap+(0x2000 if alloc[0]==0 else 0x3000);alloc[0]+=1;machine.reg_write(UC_X86_REG_RAX,ptr)
            elif address==stubs+0x300:
                if rcx!=1:raise AssertionError('Unexpected sleep')
                sleep.append(.001)
            elif address==base+0x7828:machine.mem_write(rcx,bytes([rdx&255])*r8)
            elif address==base+0x79a6:machine.mem_write(rcx,bytes(machine.mem_read(rdx,r8)))
            sp=machine.reg_read(UC_X86_REG_RSP);machine.reg_write(UC_X86_REG_RIP,struct.unpack('<Q',machine.mem_read(sp,8))[0]);machine.reg_write(UC_X86_REG_RSP,sp+8)
        uc.hook_add(UC_HOOK_CODE,hook);uc.emu_start(base+0x4c80,stubs+0x400,count=200000)
        if uc.reg_read(UC_X86_REG_RIP)!=stubs+0x400:raise AssertionError('Original query did not return')
        if (bool(bytes(uc.mem_read(command+8,1))[0]),observed,sleep)!=(result.source_mode,model_log,waits):
            raise AssertionError(f'Composed mode-query mismatch in case {scenario}')
    return {'sha256':digest,'cases':36,'method':'Original mode-query and both property retry layers; mocked COM method, allocator, copy and sleep',
            'scope':'No OS property service, Linux device transport, firmware or hardware executed', 'hardware_accessed':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    a=p.parse_args();result=verify(a.dll);Path(a.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
