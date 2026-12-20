#!/usr/bin/env python3
"""Compare independent 200-to-100 sampling against isolated service code."""
import argparse,hashlib,json,random,struct
from pathlib import Path
from sranipal_linux.limited_image_conversion import LimitedRegion,sample_limited_region,_sequence_gate
EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
def verify(path,*,sequence_gate=_sequence_gate):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
    from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_ESI,UC_X86_REG_EBX,UC_X86_REG_EIP,UC_X86_REG_EDI
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Wrong platform service')
    pe=pefile.PE(data=data);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image());uc.mem_map(0x20000000,0x40000);uc.mem_map(0x30000000,0x10000)
    source,target,stack=0x20000000,0x20020000,0x30008000
    rng=random.Random(0x632d10)
    for case in range(100):
        stride=rng.randrange(200,260);offset=rng.randrange(0,100)
        image=rng.randbytes(offset+stride*200)
        uc.mem_write(source,image);uc.mem_write(target,bytes(10000));uc.mem_write(stack,bytes(128))
        uc.mem_write(stack+0x14,struct.pack('<I',stride));uc.mem_write(stack+0x28,struct.pack('<I',source))
        uc.mem_write(stack+0x2c,struct.pack('<I',offset))
        uc.reg_write(UC_X86_REG_ESP,stack);uc.reg_write(UC_X86_REG_ESI,target);uc.reg_write(UC_X86_REG_EBX,10000)
        uc.emu_start(0x632e0a,0x632e46,count=1000000)
        if uc.reg_read(UC_X86_REG_EIP)!=0x632e46:raise AssertionError('Original sampling loop did not finish')
        expected=sample_limited_region(image,LimitedRegion(case%2,200,200,stride,offset),bits_per_pixel=8)
        if bytes(uc.mem_read(target,10000))!=expected:raise AssertionError(f'Sampling mismatch in case {case}')
    # Compare source gate before the callback's independent image conversion.
    owner=0x20000000;record=0x20020000
    def stop_gate(machine,address,size,_):
        if address in (0x6331a0,0x63328e):machine.emu_stop()
    uc.hook_add(UC_HOOK_CODE,stop_gate,begin=0x63316c,end=0x63328e)
    for case in range(1000):
        previous=rng.randrange(2**32)
        sequence=(previous+rng.choice((0,1,2,3,-1,0x80000000)))&0xffffffff
        first=bool(rng.randrange(2));second=bool(rng.randrange(2))
        uc.mem_write(owner+0x1c64c,struct.pack('<I',previous))
        uc.mem_write(owner+0x1c624,struct.pack('<I',first));uc.mem_write(owner+0x1c638,struct.pack('<I',second))
        uc.mem_write(record+0x10,struct.pack('<I',sequence))
        uc.reg_write(UC_X86_REG_EDI,owner);uc.reg_write(UC_X86_REG_ESI,record)
        uc.emu_start(0x63316c,0x63328e,count=100)
        actual_admitted=uc.reg_read(UC_X86_REG_EIP)==0x6331a0
        actual_previous=struct.unpack('<I',uc.mem_read(owner+0x1c64c,4))[0]
        if (actual_admitted,actual_previous)!=sequence_gate(previous,first,second,sequence):
            raise AssertionError('Limited-image sequence gate differs')
    return {'service_sha256':EXPECTED,'cases':100,'bytes_per_case':10000,'all_pixels_match':True,
            'sequence_gate_cases':1000,'all_sequence_gate_results_match':True,
            'scope':'isolated 32-bit sampling and sequence gate with safe bounded input; hardware unverified'}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();out=verify(a.service);a.output.write_text(json.dumps(out,indent=2)+'\n');print(json.dumps(out,indent=2))
