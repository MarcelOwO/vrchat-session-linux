#!/usr/bin/env python3
"""Compare legacy lip numerics against isolated original instructions."""
import argparse,gc,json,struct
from pathlib import Path
import numpy as np
from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1
from lip_oracle import EXPECTED_SHA256, LipOracle
from verify_lip_postprocess import trajectories

def verify(path):
 gc.disable()  # Unicorn's dynamic register classes must survive a long run.
 cases=[]
 for name,frames in trajectories():
  oracle=LipOracle(path, version=1)
  translated=LipPostprocessorV1()
  if bytes(translated.memory)[0x90:]!=oracle.state()[0x90:]:
   raise AssertionError('Initial state differs')
  for index,raw in enumerate(frames):
   expected=struct.pack('<27f', *oracle.step(raw))
   actual=translated.step(raw)
   if actual.tobytes()!=expected:
    other=np.frombuffer(expected,dtype='<f4');raise AssertionError(f'{name} {index}: output differs at {np.flatnonzero(actual!=other).tolist()}')
   if bytes(translated.memory)[0x90:]!=oracle.state()[0x90:]:
    x=bytes(translated.memory);y=oracle.state();raise AssertionError(f'{name} {index}: state differs at {[hex(i) for i in range(0x90,0x310) if x[i]!=y[i]][:15]}')
  cases.append({'name':name,'frames':len(frames),'all_27_output_floats_and_state_bit_exact':True})
 return {'dll_sha256':EXPECTED_SHA256,'method':'Isolated original numeric instructions; no vendor process or device I/O',
         'cases':cases,'frames_compared':sum(x['frames'] for x in cases),'hardware_verified':False}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',type=Path);p.add_argument('--output',type=Path,required=True)
 a=p.parse_args();result=verify(a.dll);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
