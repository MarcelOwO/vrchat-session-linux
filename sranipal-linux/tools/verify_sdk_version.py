#!/usr/bin/env python3
"""Inspect and emulate the reference SDK version getter without a loader."""
import argparse,hashlib,json,struct
from pathlib import Path

EXPECTED={
 '58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e':'1.3.0.8',
 'ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7':'1.3.2.0',
}
def verify(path):
 import pefile
 from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
 from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RAX,UC_X86_REG_RIP
 blob=Path(path).read_bytes();digest=hashlib.sha256(blob).hexdigest()
 if digest not in EXPECTED:raise ValueError('Unexpected reference SDK')
 pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
 uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
 uc.mem_write(base,pe.get_memory_mapped_image());memory=0x20000000;stop=0x30000000
 uc.mem_map(memory,0x10000);uc.mem_map(stop,0x1000)
 stack=memory+0x8000;output=memory+0x100
 uc.mem_write(stack,struct.pack('<Q',stop));uc.reg_write(UC_X86_REG_RSP,stack);uc.reg_write(UC_X86_REG_RCX,output)
 uc.emu_start(base+0x7c80,stop,count=20)
 pointer=struct.unpack('<Q',uc.mem_read(output,8))[0]
 expected=EXPECTED[digest].encode()+b'\0'
 if uc.reg_read(UC_X86_REG_RIP)!=stop or uc.reg_read(UC_X86_REG_RAX)!=0 or bytes(uc.mem_read(pointer,len(expected)))!=expected:
  raise AssertionError('Version getter result differs from reference')
 return {'sdk_sha256':digest,'reference_version':EXPECTED[digest],
         'observed_contract':'writes pointer to static ASCII version and returns 0',
         'linux_version':'0.1.0-linux', 'linux_value_intentionally_distinct':True,
         'device_calls_executed':False}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',type=Path);p.add_argument('--output',type=Path,required=True)
 a=p.parse_args();r=verify(a.dll);a.output.write_text(json.dumps(r,indent=2)+'\n');print(json.dumps(r,indent=2))
