#!/usr/bin/env python3
"""Compare gaze one-euro translation to isolated original camera instructions."""
import argparse,hashlib,json,random,struct
from pathlib import Path
from sranipal_linux.gaze_filter import GazeOneEuro
EXPECTED='0755f9261e8561e8aeccb53e40ce69443a6c31cd91a5bbf0f429c5a490ac6dc2'
def bits(x):return struct.unpack('<Q',struct.pack('<d',x))[0]
def verify(path):
 import pefile
 from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
 from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RIP,UC_X86_REG_XMM0,UC_X86_REG_XMM1,UC_X86_REG_XMM2
 blob=Path(path).read_bytes()
 if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong camera module')
 pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
 uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
 state=0x20000000;stack=0x30000000;stop=0x40000000
 uc.mem_map(state,0x1000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
 def hook(uc,address,size,_):
  if address==base+0x1070:
   sp=uc.reg_read(UC_X86_REG_RSP);ret=struct.unpack('<Q',uc.mem_read(sp,8))[0]
   uc.reg_write(UC_X86_REG_XMM0,uc.reg_read(UC_X86_REG_XMM0)&~(1<<63))
   uc.reg_write(UC_X86_REG_RSP,sp+8);uc.reg_write(UC_X86_REG_RIP,ret)
 uc.hook_add(UC_HOOK_CODE,hook);rng=random.Random(0x4ad0);cases=0
 for beta in (0.,.007,.2,1.):
  uc.mem_write(state,struct.pack('<5d',120.,1.,beta,1.,-1.)+bytes(48));filter=GazeOneEuro(sensitivity=beta)
  t=0.
  for i in range(2000):
   value=rng.uniform(-4,4);t+=rng.choice((0.,.001,.008,.016,.1))
   sp=stack+0xff08;uc.mem_write(sp,struct.pack('<Q',stop));uc.reg_write(UC_X86_REG_RSP,sp)
   uc.reg_write(UC_X86_REG_RCX,state);uc.reg_write(UC_X86_REG_XMM1,bits(value));uc.reg_write(UC_X86_REG_XMM2,bits(t))
   uc.emu_start(base+0x4ad0,stop,count=10000)
   actual=filter.step(value,t);original=uc.reg_read(UC_X86_REG_XMM0)&((1<<64)-1)
   if bits(actual)!=original:raise AssertionError(f'Output mismatch beta={beta} frame={i}')
   image=bytes(uc.mem_read(state,0x58))
   for offset,v in ((0,filter.frequency),(0x20,filter.last_time),(0x28,filter.signal.value),(0x30,filter.signal.raw),
                    (0x40,filter.derivative.value),(0x48,filter.derivative.raw)):
    if image[offset:offset+8]!=struct.pack('<d',v):raise AssertionError(f'State mismatch at {offset:#x}')
   cases+=1
 return {'module_sha256':EXPECTED,'frames_compared':cases,'output_and_numeric_state_bit_exact':True,
         'method':'Original one-euro instructions, only fabs stubbed; finite monotonic synthetic input',
         'hardware_verified':False,'clock_mapping_verified':False}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',type=Path);p.add_argument('--output',type=Path,required=True)
 a=p.parse_args();result=verify(a.dll);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
