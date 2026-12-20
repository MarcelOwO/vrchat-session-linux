#!/usr/bin/env python3
"""Compare foveated field decoding with isolated original parser instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_PROT_READ,UC_PROT_WRITE,UC_PROT_EXEC,UC_HOOK_BLOCK,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX,UC_X86_REG_ECX,UC_X86_REG_EBX,UC_X86_REG_MXCSR
from sranipal_linux.tobii_foveated import decode_foveated_payload,foveated_native_record
from sranipal_linux.tobii_wearable import WearableField

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
def typed(tag,payload):return bytes([tag])+struct.pack('>I',len(payload))+payload
def descriptor(value):return typed(5,struct.pack('>I',value))

def verify(path):
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Wrong Tobii platform service')
    pe=pefile.PE(data=data);base=pe.OPTIONAL_HEADER.ImageBase
    if struct.unpack('<I',pe.get_data(0x152b0+9*4,4))[0]!=0x4151a1:
        raise AssertionError('Unexpected 0x509 dispatch')
    targets=struct.unpack('<6I',pe.get_data(0x18618,24))
    if targets!=(0x4182a2,0x4182ce,0x4182f1,0x4182f1,0x4182f1,0x41832c):
        raise AssertionError('Unexpected field dispatch')
    if pe.get_data(0x181ad,7)!=bytes.fromhex('c746080d000000') or struct.unpack('<I',pe.get_data(0x243cf4+12*4,4))[0]!=0x643b66:
        raise AssertionError('Unexpected foveated converter dispatch')
    uc=Uc(UC_ARCH_X86,UC_MODE_32)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095,UC_PROT_READ|UC_PROT_EXEC)
    uc.mem_write(base,pe.get_memory_mapped_image())
    context,obj,buffer,payload,stack,stop=0x20000000,0x20001000,0x20002000,0x20010000,0x30000000,0x40000000
    uc.mem_map(context,0x20000,UC_PROT_READ|UC_PROT_WRITE)
    uc.mem_map(stack,0x10000,UC_PROT_READ|UC_PROT_WRITE)
    uc.mem_map(stop,0x1000,UC_PROT_READ|UC_PROT_EXEC)
    section=next(s for s in pe.sections if s.Name.rstrip(b'\0')==b'.text')
    low,high=base+section.VirtualAddress,base+section.VirtualAddress+section.Misc_VirtualSize
    def guard(uc,address,size,_):
        if not low<=address<high:raise RuntimeError(f'Parser escaped source text at {address:#x}')
    uc.hook_add(UC_HOOK_BLOCK,guard);uc.reg_write(UC_X86_REG_MXCSR,0x1f80)
    def memset_hook(uc,address,size,_):
        if address!=0x5d2b90:return
        sp=uc.reg_read(UC_X86_REG_ESP)
        ret,dest,value,length=struct.unpack('<4I',uc.mem_read(sp,16))
        uc.mem_write(dest,bytes([value&255])*length)
        uc.reg_write(UC_X86_REG_EAX,dest);uc.reg_write(UC_X86_REG_ESP,sp+4);uc.reg_write(UC_X86_REG_EIP,ret)
    uc.hook_add(UC_HOOK_CODE,memset_hook)
    rng=random.Random(509);compared=0
    for case in range(100):
        packet=descriptor((6<<16)|0xbb8)
        for field in range(1,7):
            packet+=descriptor(0x20bb9)+typed(2,struct.pack('>I',field))
            def fixed():return typed(3,struct.pack('>i',rng.randrange(-2**31,2**31)))
            if field==1:packet+=typed(6,struct.pack('>Q',rng.randrange(2**64)))
            elif field==2:packet+=typed(2,struct.pack('>I',(0,1,2,3,0xffffffff)[case%5]))
            elif field in (3,4,5):packet+=descriptor(0x31f42)+b''.join(fixed() for _ in range(3))
            else:packet+=fixed()
        result=decode_foveated_payload(packet)
        uc.mem_write(context,bytes(0x1000));uc.mem_write(obj,bytes(0x100));uc.mem_write(buffer,bytes(0x6000));uc.mem_write(payload,packet)
        uc.mem_write(context+0x438,struct.pack('<I',len(packet)));uc.mem_write(context+0x440,struct.pack('<II',0,payload))
        uc.mem_write(context+0x470,struct.pack('<I',buffer));sp=stack+0xff00
        uc.mem_write(sp,struct.pack('<III',stop,context,obj));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x418190,stop,timeout=1_000_000,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX)!=0:
            raise AssertionError('Original foveated parser did not succeed')
        if struct.unpack('<I',uc.mem_read(context+0x440,4))[0]!=len(packet):raise AssertionError('Consumption mismatch')
        for index,field in enumerate(result):
            entry=buffer+0x208+index*0x210
            if struct.unpack('<I',uc.mem_read(entry,4))[0]!=field.field_id:raise AssertionError('Field ID mismatch')
            value=field.value
            if isinstance(value,tuple):expected=struct.pack('<3f',*value)
            elif isinstance(value,float):expected=struct.pack('<f',value)
            else:expected=struct.pack('<Q' if field.field_id==1 else '<I',value)
            if bytes(uc.mem_read(entry+0x10,len(expected)))!=expected:
                raise AssertionError(f'Field value mismatch: {case,field.field_id}')
            compared+=1
        sp=stack+0xf000;uc.reg_write(UC_X86_REG_ESP,sp)
        uc.reg_write(UC_X86_REG_ECX,obj);uc.reg_write(UC_X86_REG_EBX,context)
        uc.emu_start(0x643b66,0x643cbd,timeout=1_000_000,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=0x643cbd:raise AssertionError('Converter did not reach callback boundary')
        if bytes(uc.mem_read(sp+0x10,56))!=foveated_native_record(result):raise AssertionError('Foveated intermediate record mismatch')
    for values in ((),(2,3),(1,2),(0xffffffff,1),(2,0)):
        uc.mem_write(buffer+8,struct.pack('<I',len(values)))
        for index,value in enumerate(values):
            entry=buffer+0x208+index*0x210
            uc.mem_write(entry,struct.pack('<III',2,0,1))
            uc.mem_write(entry+0x10,struct.pack('<I',value))
        sp=stack+0xf000;uc.reg_write(UC_X86_REG_ESP,sp)
        uc.reg_write(UC_X86_REG_ECX,obj);uc.reg_write(UC_X86_REG_EBX,context)
        uc.emu_start(0x643b66,0x643cbd,timeout=1_000_000,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=0x643cbd:raise AssertionError('Enum converter did not finish')
        expected=foveated_native_record(WearableField(2,value) for value in values)
        if bytes(uc.mem_read(sp+0x10,56))!=expected:raise AssertionError('Enum update mismatch')
    return {'sha256':EXPECTED,'packets':100,'fields_compared':compared,'source_parser':'0x418190',
        'opcode':0x509,'intermediate_records_compared':105,'intermediate_record_size':56,
        'converter_range':'0x643b66..0x643cbd','hardware_accessed':False,'field_semantics_verified':False,'downstream_conversion_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('executable');parser.add_argument('--output',required=True)
    args=parser.parse_args();result=verify(args.executable)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
