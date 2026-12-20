#!/usr/bin/env python3
"""Compare offline wearable decoder with isolated 32-bit service parser."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
from sranipal_linux.tobii_wearable import decode_wearable_payload, wearable_native_record, wearable_callback_record

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def typed(tag,payload):return bytes([tag])+struct.pack('>I',len(payload))+payload
def descriptor(value):return typed(5,struct.pack('>I',value))

def verify(executable):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_PROT_READ,UC_PROT_WRITE,UC_PROT_EXEC,UC_HOOK_BLOCK
    from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX,UC_X86_REG_MXCSR,UC_X86_REG_ECX,UC_X86_REG_EDX,UC_X86_REG_EBP,UC_X86_REG_ESI,UC_X86_REG_XMM3
    blob=Path(executable).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong platform service artifact')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    event_branch=struct.unpack('<I',pe.get_data(0x152b0+5*4,4))[0]
    event_selector=pe.get_data(0x15244+0x10,1)[0]
    event_class_branch=struct.unpack('<I',pe.get_data(0x15228+event_selector*4,4))[0]
    if event_branch!=0x415153 or event_class_branch!=0x414ee0:
        raise AssertionError('Source wearable event dispatch tables differ')
    uc=Uc(UC_ARCH_X86,UC_MODE_32)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095,UC_PROT_READ|UC_PROT_EXEC)
    uc.mem_write(base,pe.get_memory_mapped_image())
    context,obj,buffer,payload,stack,stop=0x20000000,0x20001000,0x20002000,0x20010000,0x30000000,0x40000000
    uc.mem_map(context,0x20000,UC_PROT_READ|UC_PROT_WRITE)
    uc.mem_map(stack,0x10000,UC_PROT_READ|UC_PROT_WRITE)
    uc.mem_map(stop,0x1000,UC_PROT_READ|UC_PROT_EXEC)
    section=next(s for s in pe.sections if s.Name.rstrip(b'\0')==b'.text')
    low,high=base+section.VirtualAddress,base+section.VirtualAddress+section.Misc_VirtualSize
    def guard(uc,address,size,_):
        if not low<=address<high:raise RuntimeError(f'Parser escaped source text at {address:#x}')
    uc.hook_add(UC_HOOK_BLOCK,guard)
    uc.reg_write(UC_X86_REG_MXCSR,0x1f80)
    rng=random.Random(1636)
    frame_base = stack + 0x8000
    # The service loads the upper clamp before the assignment block.
    clamp = pe.get_data(0x2ddee8, 4)
    if clamp != struct.pack('<f', 1):
        raise AssertionError('Unexpected source upper clamp')

    def original_callback(native, canary):
        uc.mem_write(context+0x800,native)
        uc.mem_write(frame_base-0x118,canary)
        uc.reg_write(UC_X86_REG_EBP,frame_base)
        uc.reg_write(UC_X86_REG_ESI,context+0x800)
        uc.reg_write(UC_X86_REG_XMM3,struct.unpack('<I',clamp)[0])
        uc.emu_start(0x61e3ec,0x61e6f4,timeout=1_000_000,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=0x61e6f4:
            raise AssertionError('Wearable callback assignment block did not finish')
        return bytes(uc.mem_read(frame_base-0x118,252))

    def check_callback(native, label):
        canary = rng.randbytes(252)
        reference = original_callback(native, canary)
        linux = wearable_callback_record(native, canary)
        if linux != reference:
            offsets = [hex(i) for i, (a, b) in enumerate(zip(linux, reference)) if a != b]
            raise AssertionError(f'Wearable callback differs at {label}, offsets {offsets[:16]}')

    compared=0
    for case in range(100):
        identities=list(range(1,34))
        if case>=50:identities=identities+identities
        packet=descriptor((len(identities)<<16)|0xbb8)
        for field in identities:
            packet+=descriptor(0x20bb9)+typed(2,struct.pack('>I',field))
            def fixed32():return typed(3,struct.pack('>i',rng.randrange(-2**31,2**31)))
            if field==1:packet+=typed(6,struct.pack('>Q',rng.randrange(2**64)))
            elif field in (2,4,8,10,18,20):packet+=descriptor(0x31f42)+b''.join(fixed32() for _ in range(3))
            elif field in (6,7,12,13,29):packet+=fixed32()
            elif field in (16,17):
                packet+=descriptor(0x21f40)+b''.join(typed(4,struct.pack('>q',rng.randrange(-2**63,2**63))) for _ in range(2))
            elif field in (23,25):packet+=descriptor(0x21f43)+fixed32()+fixed32()
            else:packet+=typed(2,struct.pack('>I',rng.randrange(2**32)))
        result=decode_wearable_payload(packet)
        uc.mem_write(context,bytes(0x1000))
        uc.mem_write(obj,bytes(0x100))
        uc.mem_write(buffer,bytes(0x9000))
        uc.mem_write(payload,packet)
        uc.mem_write(context+0x438,struct.pack('<I',len(packet)))
        uc.mem_write(context+0x440,struct.pack('<II',0,payload))
        identity = case * 0x10203
        uc.mem_write(context+0x448,struct.pack('<4I',0x53,identity,0,0x505))
        uc.mem_write(context+0x470,struct.pack('<I',buffer))
        rsp=stack+0xff00
        uc.mem_write(rsp,struct.pack('<III',stop,context,obj))
        uc.reg_write(UC_X86_REG_ESP,rsp)
        uc.emu_start(0x414ea0,stop,timeout=1_000_000,count=500000)
        if struct.unpack('<II',uc.mem_read(obj,8)) != (identity,3):
            raise AssertionError('Wearable stream class or message identity differed')
        if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX)!=0:
            raise AssertionError('Original wearable parser did not succeed')
        consumed=struct.unpack('<I',uc.mem_read(context+0x440,4))[0]
        if consumed!=len(packet):raise AssertionError('Source payload consumption differs')
        for index,field in enumerate(result):
            entry=buffer+0x208+index*0x210
            identity=struct.unpack('<I',uc.mem_read(entry,4))[0]
            if identity!=field.field_id:raise AssertionError('Field ID differs')
            value=field.value
            if isinstance(value,tuple):expected=struct.pack('<'+'f'*len(value),*value)
            elif isinstance(value,float):expected=struct.pack('<f',value)
            else:expected=struct.pack('<Q' if identity==1 else '<I',value)
            if bytes(uc.mem_read(entry+0x10,len(expected)))!=expected:
                raise AssertionError(f'Wearable field value differs: {case,identity}')
            compared+=1
        # Execute converter only through completed local record, stopping before
        # callback dispatch. Original internal memset runs on private memory.
        uc.reg_write(UC_X86_REG_ESP,rsp)
        uc.reg_write(UC_X86_REG_ECX,obj)
        uc.reg_write(UC_X86_REG_EDX,context)
        uc.emu_start(0x642860,0x642ca8,timeout=1_000_000,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=0x642ca8:
            raise AssertionError('Original wearable converter did not reach record boundary')
        actual=bytes(uc.mem_read(uc.reg_read(UC_X86_REG_ESP)+0x10,0xd0))
        if actual!=wearable_native_record(result):
            raise AssertionError(f'Intermediate wearable record differs at packet {case}')
        check_callback(actual, f'packet {case}')
    # Fixed-point decoder samples cannot exercise signaling NaNs. Supply
    # exact binary32 bit patterns directly to the service assignment block.
    patterns = (0, 0x80000000, 1, 0x80000001, 0x3f7fffff, 0x3f800000, 0x3f800001,
                0x7f800000, 0xff800000, 0x7f9aaf98, 0xff9aaf98, 0x7fc00001, 0xffc00001)
    for case in range(len(patterns)):
        native = bytearray(rng.randbytes(208))
        for axis, offset in enumerate((0x44, 0x48, 0x88, 0x8c)):
            struct.pack_into('<I', native, offset, patterns[(case + axis) % len(patterns)])
        check_callback(bytes(native), f'binary32 case {case}')
    uc.mem_write(buffer+8,struct.pack('<I',0))
    uc.reg_write(UC_X86_REG_ESP,rsp)
    uc.reg_write(UC_X86_REG_ECX,obj)
    uc.reg_write(UC_X86_REG_EDX,context)
    uc.emu_start(0x642860,0x642ca8,timeout=1_000_000,count=500000)
    empty=bytes(uc.mem_read(uc.reg_read(UC_X86_REG_ESP)+0x10,0xd0))
    if uc.reg_read(UC_X86_REG_EIP)!=0x642ca8 or empty!=wearable_native_record(()):
        raise AssertionError('Empty source record differs')
    return {'service_sha256':EXPECTED,'packets':100,'fields_compared':compared,
            'duplicate_field_packets':50,
            'method':'Outer Windows event dispatcher and wearable parser versus independently decoded Linux fields',
            'all_field_value_bits_match':True,'device_calls_executed':False,
            'nonzero_stream_identities_verified':99,
            'event_dispatch_tables_verified':{'message_type':0x53,'opcode':0x505},
            'all_208_intermediate_record_bytes_match':True,
            'empty_record_zero_initialization_verified':True,
            'all_252_callback_record_bytes_match':True,
            'binary32_clamp_cases_per_axis':len(patterns),
            'binary32_clamp_axes_checked':4,
            'gaze_field_semantics_verified':False,'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.executable)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
