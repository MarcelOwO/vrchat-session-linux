#!/usr/bin/env python3
"""Check platform-service channel open/close USB setup in isolated code."""
import argparse,hashlib,json,struct
from pathlib import Path
EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
 import pefile
 from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
 from unicorn.x86_const import UC_X86_REG_EAX,UC_X86_REG_EBP,UC_X86_REG_ESP,UC_X86_REG_EDI,UC_X86_REG_ESI,UC_X86_REG_EBX,UC_X86_REG_EIP
 blob=Path(path).read_bytes()
 if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong source artifact')
 pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
 uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
 state=0x20000000;stack=0x30000000;uc.mem_map(state,0x10000);uc.mem_map(stack,0x10000);seen=[]
 def hook(uc,address,size,_):
  if address==0x409720:
   sp=uc.reg_read(UC_X86_REG_ESP);ret,handle,setup,out=struct.unpack('<4I',uc.mem_read(sp,16))
   seen.append((handle,*struct.unpack('<BBHHHI',uc.mem_read(setup,12))))
   uc.reg_write(UC_X86_REG_EAX,0);uc.reg_write(UC_X86_REG_ESP,sp+4);uc.reg_write(UC_X86_REG_EIP,ret)
 uc.hook_add(UC_HOOK_CODE,hook);uc.mem_write(state+0x1c,struct.pack('<I',0x12345))
 for channel in range(12):
  slot=state+0x200;uc.mem_write(slot+0x10,struct.pack('<H',channel))
  for opening in (True,False):
   seen.clear();ebp=stack+0x8000
   uc.reg_write(UC_X86_REG_EBP,ebp);uc.reg_write(UC_X86_REG_ESP,ebp-0x100)
   uc.reg_write(UC_X86_REG_EDI,state);uc.reg_write(UC_X86_REG_ESI,slot);uc.reg_write(UC_X86_REG_EBX,slot)
   uc.emu_start(0x40af2e if opening else 0x40b00d,0x40af54 if opening else 0x40b033,count=100)
   expected=(0x12345,0x41,0x41 if opening else 0x42,channel,0,0,0)
   if seen!=[expected]:raise AssertionError(f'Unexpected setup {seen}')
 return {'service_sha256':EXPECTED,'channel_indices':12,'control_requests_checked':24,
         'open_and_close_setups_match':True,'method':'Original channel setup instructions; control transfer stubbed',
         'device_commands_transmitted':False,'hardware_verified':False}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('executable',type=Path);p.add_argument('--output',type=Path,required=True)
 a=p.parse_args();result=verify(a.executable);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
