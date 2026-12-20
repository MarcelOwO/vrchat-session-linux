#!/usr/bin/env python3
"""Check tracker property builders, schemas, and numeric response paths."""
import argparse,hashlib,json,random,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX,UC_X86_REG_EDI,UC_X86_REG_MXCSR
from sranipal_linux.tobii_commands import output_frequency_query,output_frequencies_query,enabled_eye_query,output_frequency_set,enabled_eye_set
from sranipal_linux.tobii_protocol import ServiceMessage
from sranipal_linux.device_properties import decode_device_property

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
def verify(path):
    raw=Path(path).read_bytes();digest=hashlib.sha256(raw).hexdigest()
    if digest!=EXPECTED:raise ValueError('Unexpected service')
    pe=pefile.PE(data=raw);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
    memory,stack,stop=0x20000000,0x30000000,0x40000000
    for addr in (memory,stack,stop):uc.mem_map(addr,0x20000)
    uc.reg_write(UC_X86_REG_MXCSR,0x1f80);rng=random.Random(3170);count=0
    for builder,entry,opcode,schema,parser in ((output_frequency_query,0x40f630,1610,5,0x4198a0),(enabled_eye_query,0x40ef20,3170,1,0x419e00)):
        sp=stack+0x10000
        uc.mem_write(sp,struct.pack('<III',stop,opcode,memory));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x410050,stop,count=10000)
        if struct.unpack('<I',uc.mem_read(memory,4))[0]!=1 or struct.unpack('<I',uc.mem_read(memory+0x24,4))[0]!=schema:raise AssertionError('Property schema mismatch')
        for i in range(100):
            identity=rng.randrange(1,2**32)
            uc.mem_write(sp,struct.pack('<5I',stop,identity,memory,4096,0));uc.reg_write(UC_X86_REG_ESP,sp)
            uc.emu_start(entry,stop,count=10000);length=uc.reg_read(UC_X86_REG_EAX)
            if uc.reg_read(UC_X86_REG_EIP)!=stop or bytes(uc.mem_read(memory,length))!=builder(identity).encode():raise AssertionError('Property request mismatch')
            number=rng.randrange(-2**31,2**31) if opcode==1610 else (i if i<5 else rng.randrange(2**32))
            payload=bytes((3 if opcode==1610 else 2,))+struct.pack('>I',4)+struct.pack('>i' if opcode==1610 else '>I',number)
            uc.mem_write(memory,struct.pack('<6I',0,0,9,0,0,memory+0x1000));uc.mem_write(memory+0x1000,payload)
            uc.mem_write(sp,struct.pack('<III',stop,memory,memory+0x2000));uc.reg_write(UC_X86_REG_ESP,sp)
            uc.emu_start(parser,stop,count=10000)
            if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX)!=0:raise AssertionError('Original response reader failed')
            value=decode_device_property(ServiceMessage(0x52,identity,0,opcode,0,payload))
            if opcode==1610:
                if bytes(uc.mem_read(memory+0x2000,4))!=struct.pack('<f',value):raise AssertionError('Frequency conversion mismatch')
            else:
                uc.mem_write(memory+0x3008,bytes(uc.mem_read(memory+0x2000,4)))
                uc.reg_write(UC_X86_REG_EAX,memory+0x3000);uc.reg_write(UC_X86_REG_EDI,memory+0x4000)
                uc.emu_start(0x636454,0x6364c2,count=100)
                if uc.reg_read(UC_X86_REG_EIP)!=0x6364c2 or struct.unpack('<I',uc.mem_read(memory+0x4000,4))[0]!=value:raise AssertionError('Enabled-eye enum mismatch')
            count+=1
    uc.mem_write(sp,struct.pack('<III',stop,1620,memory));uc.reg_write(UC_X86_REG_ESP,sp)
    uc.emu_start(0x410050,stop,count=10000)
    if struct.unpack('<I',uc.mem_read(memory,4))[0]!=0:raise AssertionError('Frequency setter response is not empty')
    for i in range(100):
        value=struct.unpack('<f',struct.pack('<f',rng.uniform(.1,32767)))[0]
        identity=rng.randrange(1,2**32);bits=struct.unpack('<I',struct.pack('<f',value))[0]
        uc.mem_write(sp,struct.pack('<5I',stop,identity,bits,memory,4096));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x40f650,stop,count=10000);length=uc.reg_read(UC_X86_REG_EAX)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or bytes(uc.mem_read(memory,length))!=output_frequency_set(identity,value).encode():raise AssertionError('Frequency setter request mismatch')
    uc.mem_write(sp,struct.pack('<III',stop,3160,memory));uc.reg_write(UC_X86_REG_ESP,sp)
    uc.emu_start(0x410050,stop,count=10000)
    if struct.unpack('<I',uc.mem_read(memory,4))[0]!=0:raise AssertionError('Enabled-eye setter response is not empty')
    for i in range(100):
        value=1+i%3;identity=rng.randrange(1,2**32)
        uc.mem_write(sp,struct.pack('<5I',stop,identity,value,memory,4096));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x40ef40,stop,count=10000);length=uc.reg_read(UC_X86_REG_EAX)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or bytes(uc.mem_read(memory,length))!=enabled_eye_set(identity,value).encode():raise AssertionError('Enabled-eye setter request mismatch')
    uc.mem_write(sp,struct.pack('<III',stop,1630,memory));uc.reg_write(UC_X86_REG_ESP,sp)
    uc.emu_start(0x410050,stop,count=10000)
    if struct.unpack('<I',uc.mem_read(memory,4))[0]!=1 or struct.unpack('<I',uc.mem_read(memory+0x24,4))[0]!=6:raise AssertionError('Enumeration schema mismatch')
    for i in range(100):
        identity=rng.randrange(1,2**32)
        uc.mem_write(sp,struct.pack('<5I',stop,identity,memory,4096,0));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x40f610,stop,count=10000);length=uc.reg_read(UC_X86_REG_EAX)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or bytes(uc.mem_read(memory,length))!=output_frequencies_query(identity).encode():raise AssertionError('Enumeration request mismatch')
        numbers=[rng.randrange(-2**31,2**31) for _ in range(i%26)]
        payload=b'\x18'+struct.pack('>II',4+4*len(numbers),len(numbers))+b''.join(struct.pack('>i',x) for x in numbers)
        uc.mem_write(memory,struct.pack('<6I',0,0,len(payload),0,0,memory+0x1000));uc.mem_write(memory+0x1000,payload)
        uc.mem_write(sp,struct.pack('<5I',stop,memory,memory+0x2000,memory+0x3000,10));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x419910,stop,count=10000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX)!=0:raise AssertionError('Enumeration parser failed')
        result=decode_device_property(ServiceMessage(0x52,identity,0,1630,0,payload))
        observed=struct.unpack('<I',uc.mem_read(memory+0x3000,4))[0]
        if observed!=len(result) or bytes(uc.mem_read(memory+0x2000,4*observed))!=struct.pack('<'+'f'*len(result),*result):raise AssertionError('Enumeration values differ')
        if struct.unpack('<I',uc.mem_read(memory+16,4))[0]!=len(payload):raise AssertionError('Enumeration did not consume discarded entries')
    return {'sha256':digest,'request_cases':count,'response_cases':count,'setter_request_cases':100,'enabled_eye_setter_cases':100,'frequency_enumeration_cases':100,'schemas':{'1610':5,'3170':1,'1620':[],'3160':[],'1630':6},'scope':'Original builders, schema lookup, scalar/array readers and enabled-eye numeric mapping; transaction, locks, hardware and enum labels unverified','hardware_accessed':False}
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('executable');p.add_argument('--output',required=True)
    a=p.parse_args();r=verify(a.executable);Path(a.output).write_text(json.dumps(r,indent=2)+'\n');print(json.dumps(r,indent=2))
