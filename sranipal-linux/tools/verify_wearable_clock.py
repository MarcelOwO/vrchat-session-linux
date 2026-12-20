#!/usr/bin/env python3
"""Compare callback header conversion with isolated 64-bit engine instructions."""
import argparse,hashlib,json,random,struct
from pathlib import Path
from sranipal_linux.wearable_clock import wearable_clock_metadata
from sranipal_linux.tobii_wearable import WearableField
EXPECTED='480be64f6c8837efbe3f302db336de64d51f8084c280af96d7e509dd2911bfc9'
def verify(path):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
    from unicorn.x86_const import UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_RSP,UC_X86_REG_RIP
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Wrong stream engine')
    pe=pefile.PE(data=data);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
    uc.mem_map(0x20000000,0x40000);uc.mem_map(0x30000000,0x10000)
    source,owner,stack=0x20000000,0x20010000,0x30008000
    rng=random.Random(0x1593e5)
    for case in range(1000):
        timestamp=rng.randrange(2**64);offset=rng.randrange(-(1<<63),1<<63);frame=rng.randrange(2**32);secondary=rng.randrange(2**32)
        uc.mem_write(source,struct.pack('<QII',timestamp,frame,secondary))
        uc.mem_write(owner+0x13db0,struct.pack('<q',offset));uc.mem_write(stack,bytes(128))
        uc.reg_write(UC_X86_REG_RCX,source);uc.reg_write(UC_X86_REG_RDX,owner);uc.reg_write(UC_X86_REG_RSP,stack)
        uc.emu_start(base+0x1593e5,base+0x15940a,count=100)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x15940a:raise AssertionError('Source callback header did not finish')
        original=struct.unpack('<QQII',uc.mem_read(stack+0x20,24))
        result=wearable_clock_metadata((WearableField(1,timestamp),WearableField(15,frame),WearableField(14,secondary)),offset=offset)
        if original!=(result.source_timestamp,result.adjusted_timestamp,result.source_frame,result.secondary):
            raise AssertionError(f'Header mismatch at case {case}')
    return {'engine_sha256':EXPECTED,'cases':1000,'all_header_values_match':True,
            'scope':'isolated 64-bit callback header arithmetic; actual synchronization offset and hardware unverified'}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('engine',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();out=verify(a.engine);a.output.write_text(json.dumps(out,indent=2)+'\n');print(json.dumps(out,indent=2))
