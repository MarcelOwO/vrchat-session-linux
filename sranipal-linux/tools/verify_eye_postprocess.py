#!/usr/bin/env python3
"""Compare fully independent eye expression numerical stage with source."""
import argparse
import json
from pathlib import Path
import random
import struct
from eye_oracle import EyeOracle, EXPECTED_SHA256
from sranipal_linux.eye_postprocess import EyePostprocessor

def verify_caller_clear(original):
    from unicorn.x86_const import UC_X86_REG_RSP, UC_X86_REG_RIP
    uc=original.uc
    sp=original.STACK+0x2000
    obj,settings=sp+0x400,sp+0x800
    uc.mem_write(sp+0x1c0,struct.pack('<Q',obj))
    uc.mem_write(obj+0x10,struct.pack('<Q',settings))
    uc.mem_write(settings+0xa,struct.pack('<H',30))
    uc.mem_write(sp+0x48,struct.pack('<Q',original.OUTPUT))
    uc.mem_write(original.OUTPUT-4,bytes([0xa5])*128)
    uc.reg_write(UC_X86_REG_RSP,sp)
    uc.emu_start(original.base+0xe36b,original.base+0xe3a9,count=600)
    if (uc.reg_read(UC_X86_REG_RIP)!=original.base+0xe3a9 or
        bytes(uc.mem_read(original.OUTPUT-4,128))!=bytes([0xa5])*4+bytes(120)+bytes([0xa5])*4):
        raise AssertionError('Original caller did not clear exactly 30 output slots')

def verify_legacy_publication(original):
    """Execute the v1 Process output copy after inference, including both metadata fields."""
    from unicorn.x86_const import UC_X86_REG_RSP, UC_X86_REG_RIP
    uc = original.uc
    sp = original.STACK + 0x1000
    obj, settings, inputs, outputs = (sp + offset for offset in (0x400,0x600,0x800,0xa00))
    src, dst = original.HEAP + 0x10000, original.HEAP + 0x20000
    weights = struct.pack('<6f',1.,0.,.2,.7,.9,.3)
    pixels = bytes((x*7+x//200)%256 for x in range(20000))
    sequence, stamp = struct.pack('<I',0x80000001), struct.pack('<I',0xffffffff)
    def pointer(address, value):
        uc.mem_write(address,struct.pack('<Q',value))
    pointer(sp+0x1c0,obj)
    pointer(obj+0x10,settings)
    uc.mem_write(settings,struct.pack('<4H',200,100,0,6))
    pointer(sp+0x1c8,inputs)
    pointer(sp+0x1d0,outputs)
    pointer(sp+0x48,src)
    for index, (offset, body) in enumerate(((0,weights),(64,pixels),(20100,sequence),(20132,stamp))):
        uc.mem_write(src+offset,body)
        pointer(outputs+24*index+16,dst+offset)
        if index:
            pointer(inputs+24*(index-1)+16,src+offset)
        uc.mem_write(dst+offset-1,bytes([0xa5])*(len(body)+2))
    uc.reg_write(UC_X86_REG_RSP,sp)
    uc.emu_start(original.base+0x43c7,original.base+0x44af,count=22000)
    if uc.reg_read(UC_X86_REG_RIP)!=original.base+0x44af:
        raise AssertionError('Legacy output copy incomplete')
    for offset, body in ((0,weights),(64,pixels),(20100,sequence),(20132,stamp)):
        if uc.mem_read(dst+offset-1,len(body)+2)!=b'\xa5'+body+b'\xa5':
            raise AssertionError(f'Legacy output copy differs at {offset}')

    # The enabled parameter-0 branch overwrites only the first three slots.
    verbose = src+20200
    pointer(inputs+3*24+16,verbose)
    pointer(sp+0x58,verbose)
    uc.mem_write(verbose+0x24,struct.pack('<f',.125))
    uc.mem_write(verbose+0x54,struct.pack('<f',.625))
    uc.mem_write(dst,weights)
    uc.emu_start(original.base+0x3f0c,original.base+0x4043,count=22000)
    if (uc.reg_read(UC_X86_REG_RIP)!=original.base+0x4043 or
            uc.mem_read(dst,24)!=struct.pack('<3f',0.,.125,.625)+weights[12:]):
        raise AssertionError('Unexpected legacy bypass values')

    previous = struct.pack('<30f',*range(30))
    uc.mem_write(dst,previous)
    uc.emu_start(original.base+0xe02c,original.base+0xe0af,count=32)
    if (uc.reg_read(UC_X86_REG_RIP)!=original.base+0xe0af or
            uc.mem_read(dst,120)!=struct.pack('<3f',0.,.125,.625)+previous[12:]):
        raise AssertionError('Unexpected v2 bypass values')



def verify(dll):
    from unicorn import UC_HOOK_MEM_WRITE
    rng=random.Random(1311)
    slot_writes=set()
    def record_write(machine,access,address,size,value,start):
        slot_writes.update(range((address-start)//4,(address+size-1-start)//4+1))

    frames=0
    for left,right in ((False,False),(True,False),(False,True),(True,True)):
        original=EyeOracle(dll)
        legacy=EyeOracle(dll,version=1)
        verify_caller_clear(original)
        verify_legacy_publication(legacy)
        hook=original.uc.hook_add(UC_HOOK_MEM_WRITE,record_write,original.OUTPUT,
                                  begin=original.OUTPUT,end=original.OUTPUT+119)
        translated=EyePostprocessor()
        if bytes(translated.memory)!=original.state():
            raise AssertionError('Independent initial state differs')
        for index in range(1400):
            if index<400:
                raw=[1,.8,.8,.2,.3]
            elif index<800:
                raw=[1,.001,.001,rng.uniform(.01,1),rng.uniform(.01,1)]
            elif index<1000:
                raw=[0,0,0,0,0]
            else:
                raw=[rng.uniform(0,1) for _ in range(5)]
            expected=original.step(raw,left_origin_valid=left,right_origin_valid=right)
            output=translated.step(raw,left_origin_valid=left,right_origin_valid=right)
            legacy_values=legacy.step(raw,left_origin_valid=left,right_origin_valid=right)
            if struct.pack('<6f',*legacy_values)!=output[:6].tobytes():
                raise AssertionError(f'Legacy SDK numerical output mismatch at flags {left,right}, frame {index}')
            if struct.pack('<30f',*expected)!=output.tobytes() or original.state()!=bytes(translated.memory):
                offsets=[hex(i) for i,(a,b) in enumerate(zip(original.state(),translated.memory)) if a!=b]
                raise AssertionError(f'Eye translation differs at flags {left,right}, frame {index}; state {offsets[:20]}; outputs {expected[:10]} versus {output[:10]}')
            frames+=1
        original.uc.hook_del(hook)
    if slot_writes!=set(range(8)):
        raise AssertionError(f'Unexpected intermediate output write coverage: {sorted(slot_writes)}')
    return {'legacy_kernel_rva':'0xefb0','legacy_frames':frames,'legacy_bypass_field_writes_verified':True,'v2_bypass_field_writes_verified':True,'legacy_publication_copy_rvas':'0x43c7..0x44af','all_six_legacy_outputs_bit_exact':True,
            'caller_zeroed_slots':30,'caller_clear_rva':'0xe36b..0xe3a9','postprocessor_output_slots_written':sorted(slot_writes),
            'sdk_frown_source_slots':[8,9],
            'source_sha256':EXPECTED_SHA256,'frames':frames,'origin_flag_combinations':4,
            'method':'Complete independent Python numerical initializer/main/frown translation versus original isolated instructions',
            'all_30_outputs_bit_exact':True,'all_864_state_bytes_bit_exact':True,
            'vendor_instructions_used_by_translation':False,'hardware_verified':False,
            'camera_model_numerical_parity_verified':False,'calibrated_gaze_implemented':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.dll)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
