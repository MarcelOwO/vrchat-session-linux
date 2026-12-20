#!/usr/bin/env python3
"""Execute original output state gates and IPC error forwarding offline.

Module lookup, allocation and memcpy are controlled stubs. No Windows process,
thread, socket, device or model is started.
"""
import argparse
import ctypes
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
from unicorn.x86_const import (UC_X86_REG_RAX, UC_X86_REG_RCX, UC_X86_REG_RDX,
                               UC_X86_REG_R8, UC_X86_REG_R9, UC_X86_REG_RIP,
                               UC_X86_REG_RSP)

HASHES = {
    "ViveSR_API.dll": "65f260a4aa80bdfbaec1748405d3376376825afa90c1e4d960760e89af30c819",
    "ViveSR_Runtime.dll": "9a10c16bd798a26459138729a9cc99389496afe302883ccaf43cfb69661e1638",
}
BASE, MEMORY = 0x180000000, 0x20000000
STACK, END = MEMORY+0x8000, MEMORY+0x9000
MODULE, TABLE, SOURCE, DESTINATION = MEMORY, MEMORY+0x1000, MEMORY+0x2000, MEMORY+0x3000
DESCRIPTORS, INTERFACE, VTABLE = MEMORY+0x4000, MEMORY+0x5000, MEMORY+0x5100


def engine(path):
    blob = path.read_bytes()
    assert hashlib.sha256(blob).hexdigest() == HASHES[path.name]
    pe = pefile.PE(data=blob)
    cpu = Uc(UC_ARCH_X86, UC_MODE_64)
    cpu.mem_map(BASE, (pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    cpu.mem_write(BASE, pe.get_memory_mapped_image())
    cpu.mem_map(MEMORY, 0x40000)
    return cpu


def complete_stub(cpu, value=0):
    stack = cpu.reg_read(UC_X86_REG_RSP)
    target, = struct.unpack('<Q',cpu.mem_read(stack,8))
    cpu.reg_write(UC_X86_REG_RAX,value&0xffffffffffffffff)
    cpu.reg_write(UC_X86_REG_RSP,stack+8)
    cpu.reg_write(UC_X86_REG_RIP,target)


def run(cpu, rva, args):
    cpu.mem_write(STACK,struct.pack('<Q',END))
    cpu.reg_write(UC_X86_REG_RSP,STACK)
    for reg,value in zip((UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8,UC_X86_REG_R9),args):
        cpu.reg_write(reg,value)
    cpu.emu_start(BASE+rva,END,count=100000)
    assert cpu.reg_read(UC_X86_REG_RIP) == END
    return ctypes.c_int32(cpu.reg_read(UC_X86_REG_RAX)).value


def api_cases(path):
    cpu = engine(path)
    cpu.mem_write(MODULE+0x90,struct.pack('<Q',INTERFACE))
    cpu.mem_write(MODULE+0xa0,struct.pack('<I',14))  # Eye predictor, outside camera license check.
    cpu.mem_write(MODULE+0x188,struct.pack('<Q',TABLE))
    cpu.mem_write(INTERFACE,struct.pack('<Q',VTABLE))
    cpu.mem_write(VTABLE+8,struct.pack('<Q',END+0x100))
    source = bytes(range(16))
    cpu.mem_write(SOURCE,source)
    copies = []

    def stub(cpu,address,size,_):
        if address == BASE+0x9180: complete_stub(cpu,0)  # Valid active context and module ID.
        elif address == BASE+0x9080: complete_stub(cpu,MODULE)
        elif address == END+0x100: complete_stub(cpu,0)
        elif address == BASE+0x13e76:
            dest,src,count = (cpu.reg_read(r) for r in (UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8))
            copies.append(count)
            cpu.mem_write(dest,bytes(cpu.mem_read(src,count)))
            complete_stub(cpu,dest)
    for address in (BASE+0x9180,BASE+0x9080,BASE+0x13e76,END+0x100):
        cpu.hook_add(UC_HOOK_CODE,stub,begin=address,end=address)
    rows = []
    for state in range(6):
        cpu.mem_write(MODULE+0x9c,struct.pack('<I',state))
        cpu.mem_write(TABLE,struct.pack('<HHIQQ',0,0,0,16,SOURCE))
        cpu.mem_write(DESCRIPTORS,struct.pack('<HHIQQ',0,0,0,99,DESTINATION))
        cpu.mem_write(DESTINATION,b'\xa5'*16)
        copies.clear()
        size_status = run(cpu,0xc980,(77,DESCRIPTORS,1))
        size, = struct.unpack('<Q',cpu.mem_read(DESCRIPTORS+8,8))
        status = run(cpu,0xc890,(77,DESCRIPTORS,1))
        output = bytes(cpu.mem_read(DESTINATION,16))
        assert size_status == (-1 if state == 0 else 0)
        assert size == (99 if state == 0 else 16)
        assert status == (0 if state == 2 else -1)
        assert output == (source if state == 2 else b'\xa5'*16)
        rows.append(dict(state=state,size_status=size_status,reported_size=size,
                         data_status=status,output_changed=output!=b'\xa5'*16,copy_calls=list(copies)))
    # A running module returns its stored output repeatedly without a clock or
    # publication-generation predicate in the API read path.
    cpu.mem_write(MODULE+0x9c,struct.pack('<I',2))
    repeated = [run(cpu,0xc890,(77,DESCRIPTORS,1)) for _ in range(3)]
    assert repeated == [0,0,0]
    return rows


def api_repeated_field_case(path):
    """One source field can occur twice with independent destination buffers."""
    cpu = engine(path)
    cpu.mem_write(MODULE+0x90,struct.pack('<Q',INTERFACE))
    cpu.mem_write(MODULE+0x9c,struct.pack('<I',2))
    cpu.mem_write(MODULE+0xa0,struct.pack('<I',14))
    cpu.mem_write(MODULE+0x188,struct.pack('<Q',TABLE))
    cpu.mem_write(INTERFACE,struct.pack('<Q',VTABLE))
    cpu.mem_write(VTABLE+8,struct.pack('<Q',END+0x100))
    source = bytes(range(16))
    destinations = (DESTINATION, DESTINATION+0x100)
    cpu.mem_write(SOURCE,source)
    cpu.mem_write(TABLE,struct.pack('<HHIQQ',0,0,0,len(source),SOURCE))
    for index,destination in enumerate(destinations):
        cpu.mem_write(DESCRIPTORS+24*index,struct.pack('<HHIQQ',0,0,0,99+index,destination))
        cpu.mem_write(destination-16,b'\xa5'*48)
    copies = []

    def stub(cpu,address,size,_):
        if address == BASE+0x9180: complete_stub(cpu,0)
        elif address == BASE+0x9080: complete_stub(cpu,MODULE)
        elif address == END+0x100: complete_stub(cpu,0)
        elif address == BASE+0x13e76:
            dest,src,count = (cpu.reg_read(r) for r in (UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8))
            assert src == SOURCE and dest in destinations and count == len(source)
            copies.append(destinations.index(dest))
            cpu.mem_write(dest,bytes(cpu.mem_read(src,count)))
            complete_stub(cpu,dest)
    for address in (BASE+0x9180,BASE+0x9080,BASE+0x13e76,END+0x100):
        cpu.hook_add(UC_HOOK_CODE,stub,begin=address,end=address)
    size_status = run(cpu,0xc980,(77,DESCRIPTORS,2))
    sizes = [struct.unpack('<Q',cpu.mem_read(DESCRIPTORS+24*i+8,8))[0] for i in range(2)]
    assert size_status == 0 and sizes == [16,16]
    assert not copies
    status = run(cpu,0xc890,(77,DESCRIPTORS,2))
    assert status == 0 and copies == [0,1]
    for destination in destinations:
        assert bytes(cpu.mem_read(destination-16,48)) == b'\xa5'*16+source+b'\xa5'*16
    return dict(state=2,requested_fields=[0,0],size_status=size_status,reported_sizes=sizes,
                data_status=status,independent_destinations=True,copy_destination_order=copies,
                both_outputs_equal_source=True,destination_guards_preserved=True)


def runtime_cases(path):
    rows = []
    scenarios = [(17, size_error, data_error) for size_error, data_error in
                 ((-1,None),(1011,None),(0,-1),(0,13),(0,1011),(0,0))]
    scenarios += [(18, status, None) for status in (-1, 1011, 0)]
    for command,size_error,data_error in scenarios:
        cpu = engine(path)
        packet,outptr,outlen = MEMORY,MEMORY+0x2000,MEMORY+0x2010
        cpu.mem_write(packet,struct.pack('<IHHhhh',123,17,command,77,1,0)+struct.pack('<HHIQQ',0,0,0,0,0))
        heap = [MEMORY+0x10000]
        calls = []
        for iat,target in ((0xc320,END+0x100),(0xc370,END+0x110)):
            cpu.mem_write(BASE+iat,struct.pack('<Q',target))

        def stub(cpu,address,size,_):
            if address == BASE+0xa3dc:
                result=heap[0]; heap[0]+=(cpu.reg_read(UC_X86_REG_RCX)+15)&~15
                assert heap[0]<MEMORY+0x30000
                complete_stub(cpu,result)
            elif address == BASE+0x9c98: complete_stub(cpu)
            elif address == BASE+0xb106:
                dest,src,count=(cpu.reg_read(r) for r in (UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8))
                cpu.mem_write(dest,bytes(cpu.mem_read(src,count)))
                complete_stub(cpu,dest)
            elif address == END+0x100:
                calls.append('GetMultiDataSize')
                cpu.mem_write(cpu.reg_read(UC_X86_REG_RDX)+8,struct.pack('<Q',16))
                complete_stub(cpu,size_error)
            elif address == END+0x110:
                calls.append('GetMultiData')
                assert data_error is not None
                complete_stub(cpu,data_error)
        for address in (BASE+0xa3dc,BASE+0x9c98,BASE+0xb106,END+0x100,END+0x110):
            cpu.hook_add(UC_HOOK_CODE,stub,begin=address,end=address)
        run(cpu,0x80b0 if command == 17 else 0x8380,(packet,outptr,outlen,packet))
        pointer,=struct.unpack('<Q',cpu.mem_read(outptr,8))
        length,=struct.unpack('<I',cpu.mem_read(outlen,4))
        sequence,status=struct.unpack('<Hi',cpu.mem_read(pointer,6))
        expected = size_error or data_error or 0
        assert status == expected and sequence == 17
        assert length == (6 if expected else (46 if command == 17 else 30))
        assert calls == (['GetMultiDataSize', 'GetMultiData']
                         if command == 17 and not size_error else ['GetMultiDataSize'])
        rows.append(dict(command=command,size_error=size_error,data_error=data_error,reply_status=status,
                         reply_length=length,calls=calls))
    return rows


def verify(directory):
    return {
        'artifacts':HASHES,
        'method':'Original API GetMultiData/GetMultiDataSize and Runtime command17/18 instructions in Unicorn.',
        'api_state_cases':api_cases(directory/'ViveSR_API.dll'),
        'api_repeated_field_case':api_repeated_field_case(directory/'ViveSR_API.dll'),
        'runtime_forwarding_cases':runtime_cases(directory/'ViveSR_Runtime.dll'),
        'substitutions':['API module/context validation and lookup return a controlled valid module.',
                         'Module output-interface version returns zero; field source/destination are synthetic.',
                         'memcpy and Runtime allocation/free are controlled memory-only stubs.',
                         'Runtime API calls return the listed injected statuses; API state cases are separate.'],
        'limitations':['No worker, thread scheduler, real module constructor, device, model or Windows process executes.',
                       'No claim about output races, invalid field indices, or initialized-but-never-produced buffers.'],
    }


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.directory)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print('Verified six original API states, repeated fields, and nine Runtime forwarding cases')
