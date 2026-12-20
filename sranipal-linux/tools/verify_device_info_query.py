#!/usr/bin/env python3
"""Check source device-info control setup and OUT payload without device I/O."""
import argparse,hashlib,json,struct
from pathlib import Path
from sranipal_linux.usb_records import info_request,control_setup
EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
 import pefile
 from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
 from unicorn.x86_const import UC_X86_REG_EAX,UC_X86_REG_ESP,UC_X86_REG_EIP
 blob=Path(path).read_bytes()
 if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected source artifact')
 pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
 uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
 stack=0x30000000;memory=0x20000000;uc.mem_map(stack,0x10000);uc.mem_map(memory,0x1000);seen=[]
 def hook(uc,address,size,_):
  if address==0x409720:
   sp=uc.reg_read(UC_X86_REG_ESP);ret,handle,setup,out=struct.unpack('<4I',uc.mem_read(sp,16))
   typ,request,value,index,length,data=struct.unpack('<BBHHHI',uc.mem_read(setup,12))
   payload=bytes(uc.mem_read(data,length)) if typ==0x41 else b''
   seen.append((handle,typ,request,value,index,length,payload))
   uc.mem_write(out,struct.pack('<I',length));uc.reg_write(UC_X86_REG_EAX,0)
   uc.reg_write(UC_X86_REG_ESP,sp+4);uc.reg_write(UC_X86_REG_EIP,ret)
  elif address==0x401140:
   sp=uc.reg_read(UC_X86_REG_ESP);ret=struct.unpack('<I',uc.mem_read(sp,4))[0]
   uc.reg_write(UC_X86_REG_ESP,sp+4);uc.reg_write(UC_X86_REG_EIP,ret)
 uc.hook_add(UC_HOOK_CODE,hook);sp=stack+0xff00
 uc.mem_write(sp,struct.pack('<III',0xdeadbeef,0x12345,memory));uc.reg_write(UC_X86_REG_ESP,sp)
 uc.emu_start(0x40bd90,0x40be52,count=1000)
 expected=[(0x12345,*control_setup(1),info_request()),
           (0x12345,*control_setup(2),b'')]
 if seen!=expected:raise AssertionError(f'Unexpected device-info setup: {seen}')
 return {'service_sha256':EXPECTED,'out_and_in_control_setups_match':True,
         'out_payload_hex':expected[0][-1].hex(),'method':'Original instructions with USB/logging stubbed',
         'device_commands_transmitted':False,'hardware_verified':False,'device_side_effects_known':False}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('executable',type=Path);p.add_argument('--output',type=Path,required=True)
 a=p.parse_args();result=verify(a.executable);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
