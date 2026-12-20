#!/usr/bin/env python3
"""Compare isolated original foveated callback stores against Python."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32
from unicorn.x86_const import UC_X86_REG_EBP,UC_X86_REG_ECX,UC_X86_REG_EDI,UC_X86_REG_EIP
from sranipal_linux.tobii_foveated_callback import foveated_callback_record

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected Tobii service')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    if pe.get_data(0x21a098,11)!=bytes.fromhex('c784246001000060e26100'):
        raise AssertionError('Unexpected callback registration')
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    obj,source,stack=0x20000000,0x30000000,0x40000000
    uc.mem_map(obj,0x20000);uc.mem_map(source,0x1000);uc.mem_map(stack,0x10000)
    frame=stack+0x8000;rng=random.Random(0x509);count=0
    for i in range(1000):
        native=bytearray(rng.randbytes(56));struct.pack_into('<I',native,8,(i%5 if i%2 else rng.randrange(2**32)))
        initial=rng.randbytes(52);uc.mem_write(source,bytes(native));uc.mem_write(frame-0x50,initial)
        uc.mem_write(frame+0xc,struct.pack('<I',source))
        for reg,value in ((UC_X86_REG_EBP,frame),(UC_X86_REG_ECX,source),(UC_X86_REG_EDI,obj)):
            uc.reg_write(reg,value)
        uc.emu_start(0x61e296,0x61e30e,count=100)
        if uc.reg_read(UC_X86_REG_EIP)!=0x61e30e:raise AssertionError('Unexpected callback control flow')
        actual=bytes(uc.mem_read(frame-0x50,52))
        if actual!=foveated_callback_record(bytes(native),initial):raise AssertionError(f'Callback mismatch: {i}')
        count+=1
    return {'service_sha256':EXPECTED,'source_range':'0x61e296..0x61e30e','cases':count,
            'record_bytes':52,'method':'Isolated original numerical stores with randomized source and initial stack bytes',
            'limitations':'No synchronization, callback dispatch, Windows runtime or headset execution; field meanings unknown',
            'hardware_accessed':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('executable');p.add_argument('--output',required=True)
    a=p.parse_args();result=verify(a.executable);Path(a.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
