#!/usr/bin/env python3
"""Check stop-restore device reply mapping against the original service."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_ESP
from sranipal_linux.calibration_status import htc_error_from_stop_restore_response, htc_error_from_stream_engine
from verify_tobii_wire_status import wire_parser_result, WIRE_CASES

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path, *, backend='python'):
    if backend == 'rust':
        from sranipal_linux.rust_calibration import htc_error_from_stop_restore_response as convert
    elif backend == 'python':
        convert = htc_error_from_stop_restore_response
    else:
        raise ValueError('Select the python or rust backend')
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected platform service')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;image=pe.get_memory_mapped_image()
    def data(address,length):return image[address-base:address-base+length]
    def call(address,target):
        ins=data(address,5)
        if ins[0]!=0xe8 or address+5+struct.unpack('<i',ins[1:])[0]!=target:
            raise AssertionError(f'Unexpected call at {address:#x}')
    if struct.unpack('<I',data(0x6dad94+0xe0,4))[0]!=0x63b4c0:
        raise AssertionError('Unexpected restore vtable target')
    call(0x63b5eb,0x40ed70)  # opcode 1110 builder
    call(0x63b660,0x63fd80)  # await reply and convert status
    call(0x63fe14,0x641520)  # device response to transaction status
    call(0x62863a,0x6315d0)  # transaction status to stream status
    for address,expected in ((0x6282e6,'ff90e00000008bf883ff04'),
                             (0x628555,'83ff09756a'),
                             (0x6285ba,'be09000000'),
                             (0x6285c4,'85ff'),
                             (0x641520,'83f9157735')):
        expected=bytes.fromhex(expected)
        if data(address,len(expected))!=expected:raise AssertionError(f'Changed branch at {address:#x}')
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(len(image)+4095)&~4095);uc.mem_write(base,image)
    stack,stop=0x10000000,0x20000000
    uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    def execute(address,value):
        sp=stack+0x8000;uc.mem_write(sp,struct.pack('<I',stop))
        uc.reg_write(UC_X86_REG_ESP,sp);uc.reg_write(UC_X86_REG_ECX,value)
        uc.emu_start(address,stop,count=100)
        return uc.reg_read(UC_X86_REG_EAX)
    rng=random.Random(1110)
    values=list(range(22))+list(WIRE_CASES)+[22,0x7fffffff,0x80000000,0xffffffff]+[rng.getrandbits(32) for _ in range(1000)]
    transactions=set()
    for value in values:
        transaction=execute(0x641520,wire_parser_result(uc,value));transactions.add(transaction)
        # Stop caller's transaction-4 path has other effects, but the device
        # response converter cannot emit 4 (all 0..21 plus its default checked).
        if transaction==4:raise AssertionError('Response reached special transaction-4 branch')
        stream=9 if transaction==9 else execute(0x6315d0,transaction)
        expected=htc_error_from_stream_engine(stream)
        actual=convert(value)
        if actual!=expected:raise AssertionError(f'{value=} {expected=} {actual=}')
    return {'service_sha256':EXPECTED,'rea_evidence_ids':['ev_84f2d22a399c9a8df940ddd9327360eb7c2166eea1b894db784b8d6bc6aa1565',
            'ev_43d9e46a65ff80cbf79805ce0a73880393352fed59ee6c081bd9ce7ad6d1b934',
            'ev_ef84d55d1840817bfca73c5ba32006e1cc5c896336fce73adc7ccfc2dde1b28e'],
            'response_cases':len(values),'observed_transaction_values':sorted(transactions),
            'special_transaction_4_unreachable_from_device_status':True,
            'method':'static call/branch anchors and isolated original status conversion instructions',
            'scope':'successful receipt of opcode-1110 response during USB stop restore',
            'local_preflight_and_transport_failures_verified':False,'hardware_verified':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service');p.add_argument('--output',required=True)
    p.add_argument('--backend', choices=('python', 'rust'), default='python')
    args=p.parse_args();result=verify(args.service, backend=args.backend)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
