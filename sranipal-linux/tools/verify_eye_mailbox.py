#!/usr/bin/env python3
"""Check measurement buffering against isolated original callback/worker/getter."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
from sranipal_linux.eye_mailbox import HtcMeasurementMailbox

EXPECTED='ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'

def verify(path):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
    from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8,UC_X86_REG_RIP,UC_X86_REG_EAX
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong camera artifact')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    source,target,stack,stop=0x20000000,0x20001000,0x30000000,0x40000000
    uc.mem_map(source,0x10000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    for offset,length in ((0x19068,0x60),(0x1e568,0x38),(0x1e8d0,1000),(0x1ecc0,1000)):
        uc.mem_write(base+offset,bytes(length))
    rng=random.Random(0x95db);box=HtcMeasurementMailbox();operations={'callback':0,'worker':0,'consume':0}
    def call(address,rcx=0,rdx=0,r8=0,end=stop):
        rsp=stack+0xf008
        uc.mem_write(rsp,struct.pack('<Q',stop));uc.mem_write(rsp+0x38,bytes(4))
        uc.reg_write(UC_X86_REG_RSP,rsp);uc.reg_write(UC_X86_REG_RCX,rcx)
        uc.reg_write(UC_X86_REG_RDX,rdx);uc.reg_write(UC_X86_REG_R8,r8)
        uc.emu_start(base+address,end,count=10000)
        if uc.reg_read(UC_X86_REG_RIP)!=end:raise AssertionError('Original block did not finish')
        return uc.reg_read(UC_X86_REG_EAX)
    def integer(offset):return struct.unpack('<I',uc.mem_read(base+offset,4))[0]
    for case in range(5000):
        action=rng.randrange(10)
        if action<5:
            record=bytearray(252)
            struct.pack_into('<III',record,8,rng.randrange(2**32),rng.randrange(2**32),case)
            for eye in (0x18,0x60):
                for offset in (0,0x10,0x20,0x28,0x30):struct.pack_into('<I',record,eye+offset,rng.randrange(3))
                for offset,count in ((4,3),(0x14,3),(0x24,1),(0x2c,1),(0x34,2)):
                    struct.pack_into('<'+'f'*count,record,eye+offset,*[rng.uniform(-10,10) for _ in range(count)])
            for offset in (0xa8,0xb8):struct.pack_into('<I3f',record,offset,rng.randrange(3),*[rng.uniform(-10,10) for _ in range(3)])
            struct.pack_into('<I10I',record,0xd0,rng.randrange(11),*range(10))
            box.callback(record);uc.mem_write(source,bytes(record));call(0x7f30,source)
            operations['callback']+=1
        elif action<8:
            box.worker_step();call(0x95db,end=base+0x971b);operations['worker']+=1
        else:
            box.stopped=rng.randrange(10)==0;uc.mem_write(base+0x1906c,bytes([box.stopped]))
            status,sample=box.consume();original=call(0x7a40,target,target+0x200,target+0x204)
            if original!=status:raise AssertionError('Getter status differs')
            if sample is not None and (bytes(uc.mem_read(target,200))!=sample.verbose_bytes or
                struct.unpack('<II',uc.mem_read(target+0x200,8))!=(sample.source_frame,sample.source_timestamp_div1000)):
                raise AssertionError('Consumed sample differs')
            operations['consume']+=1
        if (integer(0x19094),integer(0x190a4),integer(0x1e580),integer(0x19068),bool(uc.mem_read(base+0x1906d,1)[0]))!=(box.write_index,box.read_index,box.latest_index,box.state,box.pending):
            raise AssertionError(f'Mailbox control state differs at operation {case}')
        for samples,offset,frame_offset,time_offset in ((box.ring,0x1e8d0,0x1e568,0x1e588),(box.staged,0x1ecc0,0x190a8,0x19080)):
            for index,sample in enumerate(samples):
                if (bytes(uc.mem_read(base+offset+index*200,200))!=sample.verbose_bytes or
                    integer(frame_offset+index*4)!=sample.source_frame or integer(time_offset+index*4)!=sample.source_timestamp_div1000):
                    raise AssertionError(f'Mailbox slot differs at operation {case}')
    # IsUserNeedCalibration reads the latest-indexed *staged* slot, even when
    # the callback has advanced that index before the worker publishes it.
    # Replace only mutex enter/leave with returns; execution is serialized.
    uc.mem_write(base+0x2050,b'\xc3');uc.mem_write(base+0x2070,b'\xc3')
    choices=[0.0,.35,.65,.5,-1.0,1.0,float('nan'),float('inf'),-float('inf')]
    for case in range(3000):
        index=rng.randrange(5);box.latest_index=index
        uc.mem_write(base+0x1e580,struct.pack('<I',index))
        values=[rng.choice(choices) if case<1000 else rng.uniform(-1,2) for _ in range(2)]
        data=bytearray(box.staged[index].verbose_bytes)
        struct.pack_into('<f',data,0x2c,values[0]);struct.pack_into('<f',data,0x5c,values[1])
        from sranipal_linux.eye_measurements import HtcCallbackSample
        box.staged[index]=HtcCallbackSample(0,0,bytes(data))
        uc.mem_write(base+0x1ecc0+index*200,bytes(data))
        if bool(call(0xb100)&255)!=box.is_user_calibration_needed():
            raise AssertionError(f'Calibration-needed heuristic differs in case {case}')
    return {'camera_dll_sha256':EXPECTED,'operations':operations,'total_operations':5000,
            'calibration_needed_cases':3000,
            'calibration_needed_compared_to_original':True,
            'all_measurement_slots_metadata_and_control_state_match':True,
            'scope':'Serialized callback, numeric worker block and getter; logging counter and concurrent scheduling excluded',
            'device_commands_transmitted':False,'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('dll',type=Path);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();result=verify(args.dll);args.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
