#!/usr/bin/env python3
"""Compare independent synchronization estimator to original engine code."""
import argparse,hashlib,json,random,struct
from pathlib import Path
from sranipal_linux.time_sync import TimeSyncEstimator
EXPECTED='480be64f6c8837efbe3f302db336de64d51f8084c280af96d7e509dd2911bfc9'
def verify(path,*,backend=None):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
    from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8,UC_X86_REG_R9,UC_X86_REG_RAX,UC_X86_REG_RIP
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Wrong engine')
    pe=pefile.PE(data=data);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image());uc.mem_map(0x20000000,0x10000);uc.mem_map(0x30000000,0x10000);uc.mem_map(0x40000000,0x1000)
    state=0x20000000;response=0x20001000;stack=0x30008008;stop=0x40000000
    current=[0,0,0]
    def hook(machine,address,size,_):
        if address==base+0xfad0:
            pointer=machine.reg_read(UC_X86_REG_RDX)
            machine.mem_write(pointer,struct.pack('<3q',*current))
            sp=machine.reg_read(UC_X86_REG_RSP);ret=struct.unpack('<Q',machine.mem_read(sp,8))[0]
            machine.reg_write(UC_X86_REG_RSP,sp+8);machine.reg_write(UC_X86_REG_RAX,0);machine.reg_write(UC_X86_REG_RIP,ret)
    uc.hook_add(UC_HOOK_CODE,hook,begin=base+0xfad0,end=base+0xfad0)
    rng=random.Random(0x15b620);estimator=TimeSyncEstimator(backend=backend);clock=1000000;accepted=0
    boundary_delays=(6001,6000,6001,0)
    for case in range(2000+len(boundary_delays)):
        clock+=rng.choice((1,100,29999,30000,30001,1000000,31000000))
        delay=boundary_delays[case] if case<len(boundary_delays) else rng.randrange(0,8001)
        device=max(0,clock+rng.randrange(-10000,10000))
        current[:]=[clock,clock+delay,device]
        before_index=struct.unpack('<I',uc.mem_read(state+0x1bc,4))[0]
        uc.mem_write(stack,struct.pack('<Q',stop));uc.reg_write(UC_X86_REG_RSP,stack)
        uc.reg_write(UC_X86_REG_RCX,1);uc.reg_write(UC_X86_REG_RDX,state);uc.reg_write(UC_X86_REG_R8,1);uc.reg_write(UC_X86_REG_R9,response)
        uc.emu_start(base+0x15b620,stop,count=100000)
        if uc.reg_read(UC_X86_REG_RIP)!=stop or uc.reg_read(UC_X86_REG_RAX):raise AssertionError('Original estimator failed')
        after_index=struct.unpack('<I',uc.mem_read(state+0x1bc,4))[0]
        python_accepted=estimator.update(*current)
        if python_accepted!=(after_index!=before_index):raise AssertionError('Acceptance differs')
        if python_accepted:accepted+=1
        if estimator.offset is not None:
            actual=struct.unpack('<q',uc.mem_read(state+0x1c0,8))[0]
            if actual!=estimator.offset:raise AssertionError(f'Offset mismatch at case {case}: {actual} != {estimator.offset}')
        clock+=delay
    return {'engine_sha256':EXPECTED,'backend':estimator.backend,'samples':2000+len(boundary_delays),'accepted_samples':accepted,
            'slow_replies_returning_success':2000+len(boundary_delays)-accepted,'boundary_delays_us':boundary_delays,'all_acceptance_and_offsets_match':True,
            'method':'Original estimator instructions with only transport exchange stubbed; no vendor process or device I/O',
            'hardware_verified':False}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('engine',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();out=verify(a.engine);a.output.write_text(json.dumps(out,indent=2)+'\n');print(json.dumps(out,indent=2))
