#!/usr/bin/env python3
"""Check source anchors for the compute-and-apply calibration path offline."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import pefile

SERVICE_SHA='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
ENGINE_SHA='480be64f6c8837efbe3f302db336de64d51f8084c280af96d7e509dd2911bfc9'

def verify(service_path,engine_path):
    def load(path,expected):
        data=Path(path).read_bytes()
        if hashlib.sha256(data).hexdigest()!=expected:raise ValueError('Unexpected source artifact')
        return pefile.PE(data=data)
    service=load(service_path,SERVICE_SHA);engine=load(engine_path,ENGINE_SHA)
    def read(pe,va,size):return pe.get_data(va-pe.OPTIONAL_HEADER.ImageBase,size)
    def call(pe,at,target):
        op=read(pe,at,5)
        if len(op)!=5 or op[0]!=0xe8 or at+5+struct.unpack('<i',op[1:])[0]!=target:
            raise AssertionError(f'Unexpected call at {at:#x}')
    # Engine export emits command type 9, subtype 16 through the shared RPC
    # method. This is engine-to-service evidence, not a device USB packet.
    exports={s.name:s.address+engine.OPTIONAL_HEADER.ImageBase for s in engine.DIRECTORY_ENTRY_EXPORT.symbols if s.name}
    if exports[b'tobii_calibration_compute_and_apply']!=0x1801467b0:raise AssertionError('Unexpected export')
    if read(engine,0x1801469af,4)!=b'\x41\x8d\x51\x10':raise AssertionError('Unexpected subtype')
    call(engine,0x1801469b3,0x18000f950)
    if read(engine,0x18000f9ba,8)!=b'\xc7\x44\x24\x74\x09\x00\x00\x00':raise AssertionError('Unexpected type')
    # Platform handler logs its name and in the concrete USB tracker branch
    # calls the independently tested opcode-1070 request builder, then sends
    # that request via its transaction helper.
    name=b'platmod_command_calibration_compute_and_apply\0'
    if read(service,0x6d84c4,len(name))!=name:raise AssertionError('Unexpected handler string')
    if read(service,0x625c3f,5)!=b'\x68'+struct.pack('<I',0x6d84c4):raise AssertionError('Unexpected named handler')
    call(service,0x625ce6,0x40ead0);call(service,0x625cfe,0x63fd80)
    if read(service,0x625caa,6)!=b'\x8b\x90\xd4\x00\x00\x00':raise AssertionError('Unexpected virtual fallback')
    clear_name=b'platmod_command_calibration_clear\0'
    clear_error=b'Cannot clear calibration on device %s when calibration has not been started\0'
    if read(service,0x6d7f94,len(clear_name))!=clear_name or read(service,0x6d7fd0,len(clear_error))!=clear_error:
        raise AssertionError('Unexpected clear handler strings')
    call(service,0x626a79,0x40eb10)
    if read(service,0x626b7f,3)!=b'\x83\xff\x09' or read(service,0x626bbb,5)!=b'\x68'+struct.pack('<I',0x6d7fd0):
        raise AssertionError('Unexpected clear calibration error path')
    # Execute the two original dispatch blocks with a synthetic request and
    # context. Stop before entering their handlers; no external I/O occurs.
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_32
    from unicorn.x86_const import UC_X86_REG_EBP,UC_X86_REG_ESI,UC_X86_REG_EIP,UC_X86_REG_ESP,UC_X86_REG_EDI
    uc=Uc(UC_ARCH_X86,UC_MODE_32)
    base=service.OPTIONAL_HEADER.ImageBase
    image=service.get_memory_mapped_image()
    uc.mem_map(base,(len(image)+4095)&~4095);uc.mem_write(base,image)
    memory=0x10000000;uc.mem_map(memory,0x1000)
    uc.mem_write(memory+4,struct.pack('<I',9));uc.reg_write(UC_X86_REG_EBP,memory)
    uc.emu_start(0x600061,0x6003b5,count=10)
    if uc.reg_read(UC_X86_REG_EIP)!=0x6003b5:raise AssertionError('Type-9 dispatch differs')
    call(service,0x600446,0x601090)
    uc.mem_write(memory,struct.pack('<I',16));uc.reg_write(UC_X86_REG_ESI,memory)
    uc.emu_start(0x6011f6,0x601e98,count=10)
    if uc.reg_read(UC_X86_REG_EIP)!=0x601e98:raise AssertionError('Subtype-16 dispatch differs')
    call(service,0x601eda,0x625b90)
    # A separate registration path passes its input field into the context
    # allocator, which stores it at context offset zero. It is not established
    # that the engine's later type-9 request operand is copied into this field.
    if read(service,0x5fcc80,5)!=b'\x8b\x4a\x04\x8b\xd1':raise AssertionError('Unexpected registration argument')
    call(service,0x5fcc95,0x607d30);call(service,0x607da9,0x613000)
    uc.reg_write(UC_X86_REG_ESP,memory+0x800);uc.reg_write(UC_X86_REG_EDI,16)
    uc.mem_write(memory+0x81c,struct.pack('<I',memory+0x100))
    uc.emu_start(0x61316c,0x613172,count=5)
    if uc.reg_read(UC_X86_REG_EIP)!=0x613172 or struct.unpack('<I',uc.mem_read(memory+0x100,4))[0]!=16:
        raise AssertionError('Registration context initializer differs')
    return {'service_sha256':SERVICE_SHA,'engine_sha256':ENGINE_SHA,
            'engine_export':'tobii_calibration_compute_and_apply',
            'engine_rpc_type':9,'engine_rpc_operand':16,
            'service_handler':'platmod_command_calibration_compute_and_apply',
            'concrete_usb_builder':'0x40ead0','device_opcode':1070,
            'builder_evidence':'tobii-calibration-command-conformance.json',
            'service_type9_dispatch': '0x6003b5',
            'registered_context_value16_dispatch':'0x601e98',
            'dispatch_blocks_executed_in_unicorn':True,
            'registration_value_written_to_context_verified':True,
            'clear_calibration_not_started_platform_transaction_error':9,
            'request_to_context_subtype_copy_verified':False,
            'rpc_dispatch_link_independently_verified':False,
            'device_execution_verified':False,'hardware_commands_sent':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service');parser.add_argument('engine');parser.add_argument('--output',required=True)
    args=parser.parse_args();result=verify(args.service,args.engine)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
