#!/usr/bin/env python3
"""Compare all six gaze-vector filters with original camera instructions."""
import argparse,hashlib,json,random,struct
from pathlib import Path
from sranipal_linux.frames import Verbose
from sranipal_linux.gaze_filter import GazeSmoother
EXPECTED='0755f9261e8561e8aeccb53e40ce69443a6c31cd91a5bbf0f429c5a490ac6dc2'
def hosted_wearable_camera():
    from types import SimpleNamespace
    from sranipal_linux.eye_runtime import EyeRuntime
    from sranipal_linux.hosted_eye import HostedEyeModules
    from sranipal_linux.runtime_protocol import ModuleCommand

    camera = HostedEyeModules()
    camera.create(11, 0)
    camera.command(ModuleCommand.INITIALIZE, 11, 0, 0, 1)
    camera.command(ModuleCommand.START, 11, 0, 1, 2)
    camera.set_sensitivity(.007)
    session = SimpleNamespace(decode_timed_htc_sample=lambda packet: packet.sample, close=lambda: None)
    runtime = EyeRuntime(session, association='wearable-only', publisher=lambda frame: None)
    runtime.attach_hosted_eye(camera)
    return runtime, camera


def packed_vectors(verbose):
    vectors = (verbose.combined.eye.origin_mm, verbose.combined.eye.direction,
               verbose.left.origin_mm, verbose.left.direction, verbose.right.origin_mm, verbose.right.direction)
    return struct.pack('<18f', *(getattr(vector, axis) for vector in vectors for axis in ('x', 'y', 'z')))


def verify(path):
 import pefile
 from types import SimpleNamespace
 from unittest.mock import patch
 from sranipal_linux.eye_measurements import HtcCallbackSample
 from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
 from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8,UC_X86_REG_R9,UC_X86_REG_RAX,UC_X86_REG_RIP,UC_X86_REG_XMM0
 blob=Path(path).read_bytes()
 if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong camera module')
 pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
 uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
 memory=0x20000000;stack=0x30000000;stop=0x40000000;clock=stop+0x100
 uc.mem_map(memory,0x10000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
 uc.mem_write(base+0xd268,struct.pack('<Q',clock));ticks=[0]
 def hook(uc,address,size,_):
  if address in (clock,base+0x1070):
   sp=uc.reg_read(UC_X86_REG_RSP);ret=struct.unpack('<Q',uc.mem_read(sp,8))[0]
   if address==clock:uc.reg_write(UC_X86_REG_RAX,ticks[0])
   else:uc.reg_write(UC_X86_REG_XMM0,uc.reg_read(UC_X86_REG_XMM0)&~(1<<63))
   uc.reg_write(UC_X86_REG_RSP,sp+8);uc.reg_write(UC_X86_REG_RIP,ret)
 uc.hook_add(UC_HOOK_CODE,hook)
 state=memory+0x1000;target=memory+0x3000;output=memory+0x4000
 one=struct.pack('<5d',120.,1.,.007,1.,-1.)+bytes(48)
 uc.mem_write(state,one*18);smoother=GazeSmoother();smoother.set_sensitivity(.007)
 runtime, camera = hosted_wearable_camera()
 rng=random.Random(0x39d0)
 for frame in range(1000):
  ticks[0]+=0 if frame%10==1 else rng.randrange(1,20);verbose=Verbose()
  vectors=(verbose.combined.eye.origin_mm,verbose.combined.eye.direction,verbose.left.origin_mm,verbose.left.direction,verbose.right.origin_mm,verbose.right.direction)
  for vector in vectors:vector.x,vector.y,vector.z=(rng.uniform(-1,1),rng.uniform(-1,1),rng.uniform(-1,1))
  uc.mem_write(target,bytes(verbose));sp=stack+0xff08
  uc.mem_write(sp,struct.pack('<Q',stop));uc.mem_write(sp+0x28,struct.pack('<4Q',state+9*88,state+12*88,state+15*88,output))
  uc.reg_write(UC_X86_REG_RSP,sp);uc.reg_write(UC_X86_REG_RCX,target);uc.reg_write(UC_X86_REG_RDX,state)
  uc.reg_write(UC_X86_REG_R8,state+3*88);uc.reg_write(UC_X86_REG_R9,state+6*88)
  uc.emu_start(base+0x39d0,stop,count=100000)
  actual=smoother.apply(verbose,ticks[0]/1000.)
  windows=bytes(uc.mem_read(output,72))
  if windows != packed_vectors(actual):raise AssertionError(f'Gaze vector mismatch at frame {frame}')
  # Two distinct arrivals in one CRT tick exercise the repeated-time branch.
  arrival_ns=ticks[0]*1_000_000 + (990_000 if frame%10==1 else 10_000)
  sample=HtcCallbackSample(frame, frame*8, bytes(verbose))
  packet=SimpleNamespace(message=SimpleNamespace(opcode=0x505), sample=sample)
  with patch('sranipal_linux.eye_runtime.time.monotonic_ns', return_value=arrival_ns):
   runtime.consume(packet)
  hosted=Verbose.from_buffer_copy(camera.read(11).fields[3])
  if windows != packed_vectors(hosted):raise AssertionError(f'Hosted camera gaze mismatch at frame {frame}')
 runtime.close()
 return {'module_sha256':EXPECTED,'frames_compared':1000,'includes_repeated_clock_ticks':True,'all_18_float_outputs_bit_exact':True,
         'hosted_camera_without_continuous_filter_frames_bit_exact':1000,
         'distinct_arrivals_sharing_one_millisecond_tick':100,
         'method':'Original six-vector dispatch and scalar instructions; clock and fabs stubbed',
         'hardware_verified':False,'clock_mapping_verified':False}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',type=Path);p.add_argument('--output',type=Path,required=True)
 a=p.parse_args();result=verify(a.dll);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
