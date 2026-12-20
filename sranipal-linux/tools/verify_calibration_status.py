#!/usr/bin/env python3
"""Check HTC's error switch against isolated original camera DLL code."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RAX
from sranipal_linux.calibration_status import htc_error_from_stream_engine

EXPECTED='ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'

def verify(path, *, backend='python'):
    if backend == 'rust':
        from sranipal_linux.rust_calibration import htc_error_from_stream_engine as convert
    elif backend == 'python':
        convert = htc_error_from_stream_engine
    else:
        raise ValueError('Select the python or rust backend')
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected camera DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    stack,stop=0x30000000,0x40000000
    uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    values=list(range(32))+[0x7fffffff,0x80000000,0xffffffff]
    for value in values:
        rsp=stack+0x8000;uc.mem_write(rsp,struct.pack('<Q',stop))
        uc.reg_write(UC_X86_REG_RSP,rsp);uc.reg_write(UC_X86_REG_RCX,value)
        uc.emu_start(base+0x2120,stop,count=100)
        actual=struct.unpack('<i',struct.pack('<I',uc.reg_read(UC_X86_REG_RAX)&0xffffffff))[0]
        expected=convert(value)
        if actual!=expected:raise AssertionError(f'Status {value}: {actual} != {expected}')
    return {'camera_dll_sha256':EXPECTED,'function_va':'0x180002120',
            'cases':len(values),'exact':True,'raw_device_status_mapping_verified':False,
            'hardware_commands_sent':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    p.add_argument('--backend', choices=('python', 'rust'), default='python')
    args=p.parse_args();result=verify(args.dll, backend=args.backend)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
