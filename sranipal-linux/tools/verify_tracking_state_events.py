#!/usr/bin/env python3
"""Verify power-save and paused-state notifications against source code."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EAX,UC_X86_REG_ECX,UC_X86_REG_EIP

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path, *, frequency_backend='python'):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected service executable')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;image=pe.get_memory_mapped_image()
    for address,name in ((0x6d9bd8,b'platmod_property_advanced_gaze_output_frequency_subscribe\0'),
                         (0x6d7bc4,b'platmod_property_power_save_active_subscribe\0'),
                         (0x6d8d34,b'platmod_property_device_paused_subscribe\0')):
        if image[address-base:address-base+len(name)]!=name:raise AssertionError('Property string mismatch')
    # Their property subscriptions use the same callback fields written by
    # the notification consumer, and the two event types set each flag.
    for address,raw in ((0x641cbc+11*4,'791b6400'),(0x641cbc+15*4,'351b6400'),(0x61db2c+7*4,'57da6100'),
                        (0x61da57,'8b86c8af0000'),(0x62e5f8,'c786c8af000050dd6000'),
                        (0x624905,'c78688af000030dd6000'),(0x62a4a0,'c78670af0000a0d56000'),
                        (0x61da21,'c7866cc1010001000000'),(0x61da3f,'c7866cc1010000000000'),
                        (0x61d945,'c7867cc1010001000000'),(0x61d9b0,'c7867cc1010000000000')):
        expected=bytes.fromhex(raw)
        if image[address-base:address-base+len(expected)]!=expected:raise AssertionError(f'Consumer anchor differs at {address:#x}')
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(len(image)+4095)&~4095);uc.mem_write(base,image)
    ctx,stack,stop=0x20000000,0x30000000,0x40000000
    uc.mem_map(ctx,0x20000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    from sranipal_linux.device_properties import decode_output_frequency_notification
    frequency_inputs=(0,1,-1,60<<16,(119<<16)+0x8000,2**31-1,-2**31)
    frequency_cases=tuple((1640,v,12,0x641b79,7) for v in frequency_inputs)
    frequency_pairs=((0,60),(1,120),(0xffffffff,0),(42,16777217),(0,0x80000001),(9,0xffffffff))
    frequency_cases+=tuple((1680,pair,16,0x641b35,7) for pair in frequency_pairs)
    for opcode,value,source_type,address,internal_type in frequency_cases+((3020,None,13,0x641b9c,8),
          (3030,None,14,0x641ba9,9),(3110,0,15,0x641bb6,10),(3110,1,15,0x641bb6,11),
          (3110,2,15,0x641bb6,None),(3110,0xffffffff,15,0x641bb6,None)):
        obj,buffer,payload=ctx+0x1000,ctx+0x2000,ctx+0x10000
        uc.mem_write(ctx,bytes(0x1000));uc.mem_write(obj,bytes(0x100));uc.mem_write(buffer,bytes(0x2000))
        if value is None:raw=b''
        elif opcode==1640:raw=struct.pack('>BIi',3,4,value)
        elif opcode==1680:
            raw=struct.pack('>BII',5,4,0x22af8)+b''.join(struct.pack('>BII',2,4,v) for v in value)
        else:raw=struct.pack('>BII',2,4,value)
        if raw:uc.mem_write(payload,raw)
        uc.mem_write(ctx+0x438,struct.pack('<I',len(raw)));uc.mem_write(ctx+0x440,struct.pack('<II',0,payload))
        identity = (0xffffffff - opcode) if value is not None else 0
        uc.mem_write(ctx+0x448, struct.pack('<II', 0x4e, identity))
        uc.mem_write(ctx+0x454,struct.pack('<I',opcode));uc.mem_write(ctx+0x470,struct.pack('<II',buffer,0x2000))
        sp=stack+0xff00;uc.mem_write(sp,struct.pack('<III',stop,ctx,obj));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x414ea0,stop,count=100000)
        if struct.unpack('<II',uc.mem_read(obj,8)) != (identity,6):
            raise AssertionError('Notification wire class or identity differed')
        if uc.reg_read(UC_X86_REG_EAX)!=0 or struct.unpack('<I',uc.mem_read(obj+12,4))[0]!=source_type:
            raise AssertionError('Notification parse differs')
        uc.reg_write(UC_X86_REG_ESP,sp);uc.reg_write(UC_X86_REG_ECX,obj)
        if internal_type is None:
            uc.emu_start(address,0x641bcd,count=100)
            if uc.reg_read(UC_X86_REG_EIP)!=0x641bcd or uc.reg_read(UC_X86_REG_EAX)!=1:raise AssertionError('Invalid pause value was not rejected')
            # Follow the caller through its logging path to the next parser
            # call. Stub only the filename lookup, error string and logger.
            for helper in (0x5d1410,0x402a70,0x640860):
                uc.mem_write(helper,bytes.fromhex('31c0c3'))
            uc.reg_write(UC_X86_REG_ESP,sp)
            uc.emu_start(0x6400a3,0x6401f3,count=100)
            if uc.reg_read(UC_X86_REG_EIP)!=0x6401f3:raise AssertionError('Dispatcher did not continue')
            continue
        uc.emu_start(address,0x641c74,count=100)
        result=struct.unpack('<III',uc.mem_read(sp+8,12))
        if opcode in (1640,1680):
            bits,=struct.unpack('<I',struct.pack('<f',decode_output_frequency_notification(
                raw, opcode=opcode, backend=frequency_backend)))
            if result!=(7,1,bits):raise AssertionError(f'Frequency conversion differs: {result}')
            continue
        expected_value=(1 if opcode==3020 else 0 if opcode==3030 else value)
        if result!=(internal_type,2,expected_value):raise AssertionError(f'Notification conversion differs: {result}')
    return {'service_sha256':EXPECTED,'wire_notification_type':78, 'dispatcher':'0x414ea0',
            'frequency_callback_backend':frequency_backend,'frequency_callback_bit_matches':len(frequency_cases),
            'zero_and_nonzero_message_ids_verified':True,'output_frequency_opcode':1640,'frequency_q16_inputs':frequency_inputs,
            'frequency_pair_opcode':1680,'frequency_pair_inputs':frequency_pairs,
            'power_save_active_opcode':3020,'power_save_inactive_opcode':3030,
            'paused_state_opcode':3110,'invalid_pause_values_rejected_without_dispatch':[2,4294967295],
            'caller_reached_next_parser_call_with_logging_stubbed':True,'parser_and_conversion_executed':True,
            'property_registration_and_flag_writes_checked_statically':True,'hardware_verified':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service');p.add_argument('--output',required=True)
    p.add_argument('--frequency-backend', choices=('python','rust'), default='python')
    args=p.parse_args();result=verify(args.service, frequency_backend=args.frequency_backend)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
