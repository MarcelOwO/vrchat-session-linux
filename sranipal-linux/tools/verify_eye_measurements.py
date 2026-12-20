#!/usr/bin/env python3
"""Compare per-eye SDK conversion against original isolated HTC instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
from sranipal_linux.eye_measurements import single_eye_from_wearable,verbose_from_htc_callback,sample_from_htc_callback
from sranipal_linux.frames import SingleEye,Verbose

EXPECTED='ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'

def verify(dll):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_PROT_READ,UC_PROT_WRITE,UC_PROT_EXEC
    from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_RIP
    blob=Path(dll).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong HTC camera artifact')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095,UC_PROT_READ|UC_PROT_EXEC)
    uc.mem_write(base,pe.get_memory_mapped_image())
    source,target,stack,stop=0x20000000,0x20001000,0x30000000,0x40000000
    uc.mem_map(source,0x2000,UC_PROT_READ|UC_PROT_WRITE)
    uc.mem_map(stack,0x10000,UC_PROT_READ|UC_PROT_WRITE)
    uc.mem_map(stop,0x1000,UC_PROT_READ|UC_PROT_EXEC)
    rng=random.Random(0x7bc0)
    for case in range(1000):
        record=bytearray(rng.randbytes(72))
        for offset in (0,0x10,0x20,0x28,0x30):
            struct.pack_into('<I',record,offset,rng.choice((0,1,2,0xffffffff)))
        initial=SingleEye.from_buffer_copy(rng.randbytes(48))
        expected=single_eye_from_wearable(record,initial)
        uc.mem_write(source,bytes(record))
        uc.mem_write(target,bytes(initial))
        rsp=stack+0xff08
        uc.mem_write(rsp,struct.pack('<Q',stop))
        uc.reg_write(UC_X86_REG_RSP,rsp)
        uc.reg_write(UC_X86_REG_RCX,source)
        uc.reg_write(UC_X86_REG_RDX,target)
        uc.emu_start(base+0x7bc0,stop,timeout=100000,count=1000)
        if uc.reg_read(UC_X86_REG_RIP)!=stop or bytes(uc.mem_read(target,48))!=bytes(expected):
            raise AssertionError(f'Per-eye conversion differs in case {case}')
    for case in range(1000):
        record=bytearray(rng.randbytes(252))
        for eye in (0x18,0x60):
            for offset in (0,0x10,0x20,0x28,0x30):
                struct.pack_into('<I',record,eye+offset,rng.choice((0,1,2,0xffffffff)))
        for offset in (0xa8,0xb8):struct.pack_into('<I',record,offset,rng.choice((0,1,2,0xffffffff)))
        initial=Verbose.from_buffer_copy(rng.randbytes(200))
        expected=verbose_from_htc_callback(record,initial)
        uc.mem_write(source,bytes(record));uc.mem_write(target,bytes(initial))
        rsp=stack+0xff08
        uc.mem_write(rsp,struct.pack('<Q',stop))
        uc.reg_write(UC_X86_REG_RSP,rsp);uc.reg_write(UC_X86_REG_RCX,source);uc.reg_write(UC_X86_REG_RDX,target)
        uc.emu_start(base+0x7dd0,stop,timeout=100000,count=3000)
        if uc.reg_read(UC_X86_REG_RIP)!=stop or bytes(uc.mem_read(target,200))!=bytes(expected):
            raise AssertionError(f'Full verbose conversion differs in case {case}')
        # Isolate only metadata stores, excluding global ring-buffer lifecycle.
        # Index is zero, and the source's globals are mapped private emulator RAM.
        from unicorn import UC_PROT_ALL
        uc.mem_protect(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095,UC_PROT_ALL)
        uc.mem_write(base+0x19094,struct.pack('<I',0))
        uc.mem_write(rsp+0x50,struct.pack('<Q',source))
        uc.reg_write(UC_X86_REG_RSP,rsp)
        uc.emu_start(base+0x7f66,base+0x7fa1,count=100)
        sample=sample_from_htc_callback(record)
        if (struct.unpack('<I',uc.mem_read(base+0x1e568,4))[0]!=sample.source_frame or
            struct.unpack('<I',uc.mem_read(base+0x1e588,4))[0]!=sample.source_timestamp_div1000):
            raise AssertionError(f'Callback metadata differs in case {case}')
    return {'camera_dll_sha256':EXPECTED,'cases':1000,'verbose_cases':1000,
            'method':'Independent SingleEye conversion versus original HTC numeric instructions',
            'all_48_output_bytes_bit_exact':True,'coordinate_scaling_added':False,
            'all_200_verbose_output_bytes_bit_exact':True,
            'callback_metadata_cases':1000,'callback_metadata_bit_exact':True,
            'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.dll)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
