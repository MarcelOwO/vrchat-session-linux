#!/usr/bin/env python3
"""Check the USB calibration status translation against original switch code."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import random
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_ECX,UC_X86_REG_EAX,UC_X86_REG_ESI,UC_X86_REG_EDI,UC_X86_REG_EIP
from sranipal_linux.calibration_status import stream_error_from_calibration_response
from verify_tobii_wire_status import wire_parser_result, WIRE_CASES

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path, *, backend='python'):
    if backend == 'rust':
        from sranipal_linux.rust_calibration import stream_error_from_calibration_response as convert
    elif backend == 'python':
        convert = stream_error_from_calibration_response
    else:
        raise ValueError('Select the python or rust backend')
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected platform service')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    image=pe.get_memory_mapped_image()
    # The handlers bypass generic conversion for transaction error 9. Check
    # their selected result and corresponding USB builder as separate anchors.
    cases={1010:(0x627d46,0x40ee30,0x627df2,0x627e57,8),
           1020:(0x62813e,0x40ef00,0x628555,0x6285ba,9),
           1030:(0x62523e,0x40e7b0,0x6252ea,0x62534f,9),
           1031:(0x62730d,0x40e8b0,0x6273b9,0x62741e,9),
           1060:(0x626a79,0x40eb10,0x626b7f,0x626be8,9),
           1070:(0x625ce6,0x40ead0,0x625d92,0x625df7,9),
           1080:(0x62594e,0x40eb50,0x6259fa,0x625a5f,9),
           1081:(0x62799d,0x40ec50,0x627a49,0x627aae,9),
           1470:(0x62fd89,0x40fa50,0x62fdbb,0x62fe17,8)}
    for opcode,(address,builder,branch,result,special) in cases.items():
        call=image[address-base:address-base+5]
        if len(call)!=5 or call[0]!=0xe8 or address+5+struct.unpack('<i',call[1:])[0]!=builder:
            raise AssertionError(f'Unexpected builder for {opcode}')
        if image[result-base:result-base+5]!=b'\xbe'+struct.pack('<I',special):
            raise AssertionError(f'Unexpected special result for {opcode}')
        address=branch
        if image[address-base:address-base+3]!=b'\x83\xff\x09':
            raise AssertionError('Calibration special-case branch changed')
    uc=Uc(UC_ARCH_X86,UC_MODE_32)
    uc.mem_map(base,(len(image)+4095)&~4095);uc.mem_write(base,image)
    stack,stop=0x10000000,0x20000000
    uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    owner=0x30000000;uc.mem_map(owner,0x1000)
    uc.mem_write(owner+8,struct.pack('<I',owner+0x100))
    # Only diagnostic string lookup, text formatting and logging are replaced.
    # The command's actual status branches and generic converter still execute.
    def diagnostic(machine,address,size,user):
        if address not in (0x5d1410,0x631440,0x624fc0):return
        sp=machine.reg_read(UC_X86_REG_ESP)
        machine.reg_write(UC_X86_REG_EAX,0)
        machine.reg_write(UC_X86_REG_EIP,struct.unpack('<I',machine.mem_read(sp,4))[0])
        machine.reg_write(UC_X86_REG_ESP,sp+4)
    uc.hook_add(UC_HOOK_CODE,diagnostic)
    def call(address,value):
        rsp=stack+0x8000;uc.mem_write(rsp,struct.pack('<I',stop))
        uc.reg_write(UC_X86_REG_ESP,rsp);uc.reg_write(UC_X86_REG_ECX,value)
        uc.emu_start(address,stop,count=100)
        return uc.reg_read(UC_X86_REG_EAX)
    values=list(range(32))+list(WIRE_CASES)+[0x7fffffff,0x80000000,0xffffffff]
    rng=random.Random(1081);values.extend(rng.getrandbits(32) for _ in range(1000))
    handler_cases=0
    for value in values:
        platform=call(0x641520,wire_parser_result(uc,value))
        for opcode,(_,_,_,_,special) in cases.items():
            expected=(None if opcode==1020 and platform==0 else
                      special if platform==9 else call(0x6315d0,platform))
            actual=convert(opcode,value)
            if expected!=actual:raise AssertionError(f'{opcode=} {value=} {expected=} {actual=}')
            if opcode in (1030,1080,1081):
                entry=cases[opcode][2]
                end={1030:0x625434,1080:0x625b44,1081:0x627b93}[opcode]
                uc.reg_write(UC_X86_REG_ESP,stack+0x8000)
                uc.reg_write(UC_X86_REG_ESI,owner);uc.reg_write(UC_X86_REG_EDI,platform)
                uc.emu_start(entry,end,count=1000)
                if uc.reg_read(UC_X86_REG_EIP)!=end or uc.reg_read(UC_X86_REG_ESI)!=actual:
                    raise AssertionError(f'Original collect/discard handler differs: {opcode=} {value=}')
                handler_cases+=1
    return {'service_sha256':EXPECTED,'wire_to_parser_switch_va':'0x414fa0','parser_to_transaction_va':'0x641520',
            'transaction_to_stream_va':'0x6315d0','handlers_special_case_transaction_9':True,
            'wire_0x20000508_maps_to_transaction_9':call(0x641520,wire_parser_result(uc,0x20000508))==9,
            'wire_0x20000500_maps_to_transaction_2':call(0x641520,wire_parser_result(uc,0x20000500))==2,
            'raw_status_cases':len(values),'covered_opcodes':list(cases),
            'collect_discard_original_handler_cases':handler_cases,
            'collect_discard_handler_ranges':{'1030':['0x6252ea','0x625434'],
                '1080':['0x6259fa','0x625b44'],'1081':['0x627a49','0x627b93']},
            'mocked_calls':['Diagnostic basename lookup','Diagnostic status text','Diagnostic logging'],
            'stop_success_requires_additional_service_work':True,
            'handler_branch_checked_statically':True,'hardware_verified':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service');p.add_argument('--output',required=True)
    p.add_argument('--backend', choices=('python', 'rust'), default='python')
    args=p.parse_args();result=verify(args.service, backend=args.backend)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
