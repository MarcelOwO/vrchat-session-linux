#!/usr/bin/env python3
"""Check original camera getter and independent image-buffer references."""
import argparse,hashlib,json,struct
from pathlib import Path
EXPECTED='ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'

def verify(path):
 import pefile
 blob=Path(path).read_bytes()
 if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong camera artifact')
 pe=pefile.PE(data=blob)
 def rip_target(rva,op,displacement_at,instruction_length):
  data=pe.get_data(rva,instruction_length)
  if not data.startswith(op):raise AssertionError(f'Unexpected instruction at {rva:#x}')
  return rva+instruction_length+struct.unpack_from('<i',data,displacement_at)[0]
 if rip_target(0xa1de,b'\xe8',1,5)!=0x7a40:raise AssertionError('Measurement getter changed')
 if rip_target(0xa246,b'\x48\x8d\x05',3,7)!=0x19100:raise AssertionError('Image buffer reference changed')
 if rip_target(0x8103,b'\x48\x8d\x05',3,7)!=0x19100:raise AssertionError('Callback image buffer changed')
 # Both planes fit entirely in the PE section's virtual zero-fill tail.
 section=pe.get_section_by_rva(0x19100)
 start=section.VirtualAddress
 if not start+section.SizeOfRawData<=0x19100 or 0x19100+20000>start+section.Misc_VirtualSize:
  raise AssertionError('Stereo buffer is outside zero-initialized storage')
 # Getter status zero branches to the configuration and first image read.
 # This straight-line path has no separate image-ready test.
 expected=bytes.fromhex('8944243c837c243c007426')
 if pe.get_data(0xa1e3,len(expected))!=expected:raise AssertionError('Getter condition changed')
 from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
 from unicorn.x86_const import UC_X86_REG_RAX,UC_X86_REG_RIP,UC_X86_REG_RSP,UC_X86_REG_R8,UC_X86_REG_RDX
 base=pe.OPTIONAL_HEADER.ImageBase
 uc=Uc(UC_ARCH_X86,UC_MODE_64)
 uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
 uc.mem_write(base,pe.get_memory_mapped_image())
 stack=0x20000000;device=stack+0x1000;config=device+0x100
 uc.mem_map(stack,0x2000)
 uc.mem_write(stack+0x200,struct.pack('<Q',device))
 uc.mem_write(device+8,struct.pack('<Q',config))
 uc.mem_write(config,struct.pack('<HH',200,100))
 for status,stop in ((13,0xa1ee),(1031,0xa1ee),(0,0xa266)):
  uc.reg_write(UC_X86_REG_RAX,status)
  uc.reg_write(UC_X86_REG_RSP,stack)
  uc.emu_start(base+0xa1e3,base+stop,count=40)
  if uc.reg_read(UC_X86_REG_RIP)!=base+stop:raise AssertionError('Unexpected getter branch')
 pointer=struct.unpack('<Q',uc.mem_read(stack+0x20,8))[0]
 if (pointer!=base+0x19100 or any(uc.mem_read(pointer,20000)) or
     (uc.reg_read(UC_X86_REG_R8),uc.reg_read(UC_X86_REG_RDX))!=(100,100)):
  raise AssertionError('Unexpected initial camera buffer or dimensions')
 # Verify both copies have explicit 10,000-byte counts and rep movsb.
 if pe.get_data(0x8116,7)!=bytes.fromhex('b910270000f3a4') or pe.get_data(0x8136,7)!=bytes.fromhex('b910270000f3a4'):
  raise AssertionError('Image copy changed')
 return {'camera_dll_sha256':EXPECTED,'measurement_getter_rva':'0x7a40','callback_image_buffer_rva':'0x19100',
         'initial_zero_fill_bytes':20000,'getter_success_reaches_image_read_without_image_ready_test':True,
         'process_reads_same_image_buffer':True,'two_image_copies_10000_bytes':True,
         'scope':'Static references and emulated getter branch with fresh module memory and 200x100 configuration; callback scheduling and hardware unverified',
         'hardware_verified':False}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',type=Path);p.add_argument('--output',type=Path,required=True)
 a=p.parse_args();result=verify(a.dll);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
