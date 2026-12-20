#!/usr/bin/env python3
"""Compare eye-status scheduling with isolated source instructions.

The Windows performance counter and SetEyeStatus imports are deterministic hooks. No
Windows process, system clock, device, HID or network operation is used.
"""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RAX,UC_X86_REG_RIP
from sranipal_linux.eye_status import EyeStatusHistory,EyeStatusScheduler

EXPECTED='3cb2946f09410441543b96e0d0c60cef413279d2781d8406d931c6bf06ff6d82'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected eye prediction DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;image=pe.get_memory_mapped_image()
    if image[0xd186:0xd1a3]!=bytes.fromhex('b9c8010000e8ac6100004889442430488b7c243033c0b9c8010000f3aa'):
        raise AssertionError('Expected zero-initialized status object allocation')
    if image[0x1b96c:0x1b970]!=bytes(4) or image[0xedd0:0xedd3]!=bytes.fromhex('33c0c3'):
        raise AssertionError('Unexpected initial index or timestamp initializer')
    imports = {entry.address-base:entry.name for dll in pe.DIRECTORY_ENTRY_IMPORT for entry in dll.imports}
    for offset, name in ((0x160e8,b'_Query_perf_frequency'), (0x160b0,b'_Query_perf_counter'),
                         (0x16100,b'USBDevConnectDLL_SetEyeStatus')):
        if imports.get(offset) != name:
            raise AssertionError('Unexpected prediction module imports')
    v2 = verify_predictor(pe, image, legacy=False)
    v1 = verify_predictor(pe, image, legacy=True)
    return {'dll_sha256':EXPECTED, **v2, 'legacy':v1,
            'source_call_sites':{'v2':'0xe429..0xe460', 'legacy':'0x4307..0x4332'},
            'strict_one_second_boundary_tested':True, 'clock_counter_frequency_hz':100_000_000, 'v2_timestamp_initializer_verified':True,
            'rea_constructor_evidence':['ev_21e52a4bc6a7be0c940c1093da406fb838d39415375c715945ed89ce274fb790','ev_96e23efb1ce23230cdedc824863b1da58d370dc19d23b3fccf1d6c906468db51'],
            'method':'Original postprocessor return sites through status, perf-counter conversion, dispatch and return with synthetic outputs, counter ticks and sender',
            'limitations':'Fresh zero-filled histories. Counter ticks and HID returns simulated. Physical status effects and full multi-instance module lifecycle unverified.',
            'hardware_verified':False}


def verify_predictor(pe, image, *, legacy):
    base = pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,image)
    state,stack,stop,device=0x20000000,0x30000000,0x40000000,0x40001000
    uc.mem_map(state,0x1000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x2000)
    frequency, counter = device+0x100, device+0x200
    for offset, function in ((0x160e8,frequency), (0x160b0,counter), (0x16100,device)):
        uc.mem_write(base+offset,struct.pack('<Q',function))
    uc.mem_write(state,bytes(0x1c8))
    if legacy:
        entry, finish = 0x4307, 0x4332
        index_ptr, history_ptr, last_ptr = base+0x1b960, base+0x1b870, base+0x1b860
    else:
        # The constructor calls this clock initialiser on +0x1a0 and +0x1a8.
        for offset in (0x1a0,0x1a8):
            uc.mem_write(state+offset,bytes([0xa5])*8)
            sp = stack+0xf000
            uc.mem_write(sp,struct.pack('<Q',stop))
            uc.reg_write(UC_X86_REG_RSP,sp)
            uc.reg_write(UC_X86_REG_RCX,state+offset)
            uc.emu_start(base+0xed80,stop,count=100)
            if uc.reg_read(UC_X86_REG_RIP)!=stop or uc.mem_read(state+offset,8)!=bytes(8):
                raise AssertionError('Original predictor timestamp initialiser did not clear state')
        entry, finish = 0xe429, 0xe460
        index_ptr, history_ptr, last_ptr = base+0x1b96c, state+0xa4, state+0x1a0
    if (uc.mem_read(index_ptr,4) != bytes(4) or uc.mem_read(last_ptr,8) != bytes(8)
            or any(uc.mem_read(history_ptr+offset,64) != bytes(64) for offset in (0,120))):
        raise AssertionError('Expected zero-filled initial status state')
    outer, output = state+0x300, state+0x500
    uc.mem_write(outer+0x10,struct.pack('<Q',state))
    fake={'times':[],'return_code':0,'calls':[]}
    def hook(uc,address,size,_):
        if address==frequency:
            uc.reg_write(UC_X86_REG_RAX,100_000_000)
        elif address==counter:
            if not fake['times']:raise RuntimeError('Unexpected performance-counter call')
            uc.reg_write(UC_X86_REG_RAX,fake['times'].pop(0)//10)
        elif address==device:
            fake['calls'].append(uc.reg_read(UC_X86_REG_RCX)&0xff);uc.reg_write(UC_X86_REG_RAX,fake['return_code']&0xffffffff)
        else:return
        sp=uc.reg_read(UC_X86_REG_RSP);target=struct.unpack('<Q',uc.mem_read(sp,8))[0]
        uc.reg_write(UC_X86_REG_RSP,sp+8);uc.reg_write(UC_X86_REG_RIP,target)
    uc.hook_add(UC_HOOK_CODE,hook)
    history=EyeStatusHistory.fresh_process();schedule=EyeStatusScheduler(history)
    rng=random.Random(0x1000);now=0;attempts=failures=0
    intervals=[0,1_000_000_000,10,100_000_000,10,899_999_990,10,2_000_000_000]
    intervals.extend(rng.randrange(0,400_000_000) for _ in range(300))
    for step,delta in enumerate(intervals):
        now += delta
        left, right = rng.random(), rng.random()
        code = 0 if step % 3 else 7
        stamp = now//10*10
        history.record(left,right);expected=schedule.attempt(stamp)
        fake['return_code']=code;fake['calls']=[];fake['times']=[now]
        if expected is not None:
            attempts+=1
            if code==0:fake['times'].append(now+120);schedule.complete(0,completed_ns=stamp+120)
            else:failures+=1;schedule.complete(code)
        # Avoid the optional source logging callback; it is unrelated to timing.
        uc.mem_write(base+(0x1b964 if legacy else 0x1b968),struct.pack('<i',2))
        sp = stack+0xf000
        uc.mem_write(sp+0x48,struct.pack('<Q',output))
        uc.mem_write(sp+0x1c0,struct.pack('<Q',outer))
        uc.mem_write(output,struct.pack('<30f',left,right,*([.5]*28)))
        uc.reg_write(UC_X86_REG_RSP,sp)
        uc.emu_start(base+entry,base+finish,count=100000)
        if uc.reg_read(UC_X86_REG_RIP)!=base+finish or fake['times']:raise AssertionError('Unexpected source control flow')
        if fake['calls']!=([] if expected is None else [expected]):raise AssertionError(f'Status dispatch mismatch at {step}')
        source_last=struct.unpack('<q',uc.mem_read(last_ptr,8))[0]
        if source_last!=schedule.last_success_ns:raise AssertionError(f'Status success timestamp mismatch at {step}')
        actual_index=struct.unpack('<i',uc.mem_read(index_ptr,4))[0]
        actual=(struct.unpack('<16i',uc.mem_read(history_ptr,64)),struct.unpack('<16i',uc.mem_read(history_ptr+120,64)))
        if (actual_index,actual)!=(history.index,history.histories):raise AssertionError(f'History mismatch at {step}')
    return {'frames':len(intervals), 'attempts':attempts, 'failed_attempts':failures}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.dll);Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
