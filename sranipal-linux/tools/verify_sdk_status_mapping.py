#!/usr/bin/env python3
"""Inspect source SDK's internal module status to public status mapping."""
import argparse,hashlib,json,struct
from pathlib import Path
EXPECTED='58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e'
def verify(path):
 import pefile
 from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
 from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RBX,UC_X86_REG_RIP
 blob=Path(path).read_bytes()
 if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected reference SDK')
 pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
 uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
 stack=0x20000000;output=stack+0x1000;uc.mem_map(stack,0x2000)
 def hook(uc,address,size,_):
  if address in (base+0x7c35,base+0x7c4e,base+0x7c67):uc.emu_stop()
 uc.hook_add(UC_HOOK_CODE,hook)
 for state in range(-32768,32768):
  uc.mem_write(stack+0x24,struct.pack('<h',state));uc.mem_write(output,b'\xff'*4)
  uc.reg_write(UC_X86_REG_RSP,stack);uc.reg_write(UC_X86_REG_RBX,output)
  uc.emu_start(base+0x7c1b,base+0x7c80,count=30)
  if uc.reg_read(UC_X86_REG_RIP) not in (base+0x7c35,base+0x7c4e,base+0x7c67):raise AssertionError('Status block escaped')
  actual=struct.unpack('<I',uc.mem_read(output,4))[0]
  if actual!=(1 if state in (1,3) else 2 if state==2 else 0):raise AssertionError(f'Unexpected status mapping {state}')
 return {'sdk_sha256':EXPECTED,'signed_16bit_cases':65536,'all_public_values_match':True,
         'mapping':{'1':1,'2':2,'3':1,'other':0},'method':'Original SDK status mapping instructions; module query excluded',
         'hardware_verified':False}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',type=Path);p.add_argument('--output',type=Path,required=True)
 a=p.parse_args();result=verify(a.dll);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
