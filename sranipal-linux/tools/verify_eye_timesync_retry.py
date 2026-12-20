#!/usr/bin/env python3
"""Compare the HTC eye-device retry loop against isolated instructions."""
import argparse,hashlib,json,random,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX,UC_X86_REG_RCX,UC_X86_REG_RSP,UC_X86_REG_RIP
from sranipal_linux.eye_timesync_retry import reference_timesync_retry

EXPECTED='ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'

def rust_request(clock, limit, success):
    # The original decrements its limit before the first update. EyeService
    # takes the number of allowed exchanges directly.
    attempts = limit - 1
    pending = None
    next_sync = 10.
    for index in range(attempts):
        pending, due = clock.begin(next_sync, pending, 0., 1 if index == 0 else None, True)
        if not due:
            raise AssertionError('Waiting SDK request did not schedule an exchange')
        outcome = 'accepted' if index == success else 'no-sample'
        next_sync, pending, completion = clock.finish(next_sync, pending, outcome, 0., 10., attempts)
        if completion is not None:
            token, status = completion
            if token != 1 or pending is not None:
                raise AssertionError('Incorrect completed SDK request')
            return index + 1, status
    raise AssertionError('Rust retry policy exceeded its attempt limit')


def verify(path, *, rust_clock=False):
    blob=Path(path).read_bytes();digest=hashlib.sha256(blob).hexdigest()
    if digest!=EXPECTED:raise ValueError('Unexpected HTC eye device DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    clock = None
    native_cases = 0
    if rust_clock:
        from sranipal_linux.rust_eye_clock import RustEyeClock
        clock = RustEyeClock()
    rng=random.Random(0xa4b0);cases=[]
    for limit,success in [(0,None),(1,None),(2,0),(2,None),(1000,None),(1000,998)]+[(rng.randrange(0,1001),rng.randrange(0,1001)) for _ in range(100)]:
        updates=[];processed=[]
        def process():processed.append(1);return -7
        def update():
            index=len(updates);updates.append(index)
            return 0 if index==success else 9
        expected=reference_timesync_retry(process,update,limit=limit)
        uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
        stack,heap,stub=0x20000000,0x30000000,0x40000000
        for addr in (stack,heap,stub):uc.mem_map(addr,0x10000)
        sp=stack+0x8000;uc.reg_write(UC_X86_REG_RSP,sp)
        uc.mem_write(heap,struct.pack('<I',limit));uc.mem_write(sp+0x30,struct.pack('<Q',heap));uc.mem_write(sp+0x38,struct.pack('<Q',0x1234))
        uc.mem_write(sp+0x28,struct.pack('<I',0xffffffff))
        uc.mem_write(base+0x10398,struct.pack('<Q',stub));uc.mem_write(base+0x10328,struct.pack('<Q',stub+0x100))
        calls=[]
        def hook(machine,address,size,user):
            if address not in (stub,stub+0x100):return
            if machine.reg_read(UC_X86_REG_RCX)!=0x1234:raise AssertionError('Unexpected device handle')
            if address==stub:calls.append('process');ret=-7
            else:
                idx=sum(item=='update' for item in calls);calls.append('update')
                ret=0 if idx==success else 9
            machine.reg_write(UC_X86_REG_RAX,ret&0xffffffff)
            old=machine.reg_read(UC_X86_REG_RSP)
            machine.reg_write(UC_X86_REG_RIP,struct.unpack('<Q',machine.mem_read(old,8))[0]);machine.reg_write(UC_X86_REG_RSP,old+8)
        uc.hook_add(UC_HOOK_CODE,hook);uc.emu_start(base+0xa4ed,base+0xa53a,count=100000)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0xa53a:raise AssertionError('Retry loop did not terminate')
        actual=struct.unpack('<i',uc.mem_read(sp+0x28,4))[0]
        if actual!=expected.status or calls!=['process','update']*expected.attempts:
            raise AssertionError(f'Retry mismatch: {limit}, {success}')
        if clock is not None and limit >= 2:
            if rust_request(clock, limit, success) != (len(calls) // 2, actual):
                raise AssertionError(f'Rust attempt count or SDK status differs: {limit}, {success}')
            native_cases += 1
        cases.append({'limit':limit,'success_index':success,'attempts':expected.attempts,'status':expected.status})
    code=pe.get_data(0x79ce,6)
    if code!=bytes.fromhex('c700e8030000'):raise AssertionError('Default limit instruction differs')
    result = {'sha256':digest,'cases':len(cases),'max_attempts':999,'source_range':'0x18000a4ed..0x18000a53a',
            'default_limit_instruction':'0x1800079ce','rea_evidence_id':'ev_821d08e26ae9d143515ce62a6372d3e957195fdec77d8a403a0627bb1f01deb0',
            'scope':'Isolated loop; callback and update functions mocked; no USB or hardware',
            'hardware_accessed':False}
    if clock is not None:
        from sranipal_linux.rust_library import default_library
        result['rust_clock'] = {
            'library_sha256': hashlib.sha256(default_library().read_bytes()).hexdigest(),
            'compared_cases': native_cases,
            'zero_attempt_cases_outside_service_range': len(cases) - native_cases,
            'compared': ['attempt_count', 'final_sdk_status'],
        }
    return result

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll');p.add_argument('--output',required=True)
    p.add_argument('--rust-clock', action='store_true', help='Compare supported SDK request budgets with the native service scheduler')
    a=p.parse_args();result=verify(a.dll, rust_clock=a.rust_clock);Path(a.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
