#!/usr/bin/env python3
"""Compare the stream enumeration command, decoder, and receiver records to Tobii 1.16.36.0."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_EBP, UC_X86_REG_EBX, UC_X86_REG_EDI, UC_X86_REG_EIP, UC_X86_REG_ESP

from sranipal_linux.device_properties import decode_device_property
from sranipal_linux.tobii_commands import stream_types_query, stream_columns_query
from sranipal_linux.tobii_protocol import ServiceMessage, ServiceProtocolError


def verify(path):
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1':
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=raw)
    base = pe.OPTIONAL_HEADER.ImageBase
    cpu = Uc(UC_ARCH_X86, UC_MODE_32)
    cpu.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    cpu.mem_write(base, pe.get_memory_mapped_image())
    ctx = 0x20000000
    data, parsed, records, callback, frame, stop, sp = (ctx + i for i in
        (0x1000, 0x7000, 0x8000, 0xd000, 0xe000, 0x10000, 0x1f000))
    cpu.mem_map(ctx, 0x20000)

    def words(addr, *items):
        cpu.mem_write(addr, struct.pack('<'+'I'*len(items), *items))

    def call(entry, *args):
        words(sp, stop, *args)
        cpu.reg_write(UC_X86_REG_ESP, sp)
        cpu.emu_start(entry, stop, count=500000)
        assert cpu.reg_read(UC_X86_REG_EIP) == stop
        return cpu.reg_read(UC_X86_REG_EAX)

    length = call(0x410de0, 42, data, 512, 0)
    assert bytes(cpu.mem_read(data, length)) == stream_types_query(42).encode()
    seen = []
    def receive(machine, address, size, _):
        stack = machine.reg_read(UC_X86_REG_ESP)
        resume, entry, context = struct.unpack('<III', machine.mem_read(stack, 12))
        assert context == 0
        number_count = 3 if opcode == 1210 else 2
        fields = struct.unpack('<'+'I'*number_count, machine.mem_read(entry, 4*number_count))
        texts = tuple(bytes(machine.mem_read(entry+4*number_count+offset, 64)).partition(b'\0')[0].decode('latin-1')
                      for offset in (0,64))
        seen.append((*fields, *texts))
        machine.reg_write(UC_X86_REG_EIP, resume)
        machine.reg_write(UC_X86_REG_ESP, stack+4)
    cpu.hook_add(UC_HOOK_CODE, receive, begin=callback, end=callback)
    # Stub the diagnostic logging path on buffer exhaustion.
    cpu.mem_write(0x5d1410, bytes.fromhex('31c0c3'))
    cpu.mem_write(0x410fa0, b'\xc3')
    assert pe.get_data(0x63f463-base, 5) == struct.pack('<BI', 0x68, 0x2ee0)
    # Execute the original API-type -> internal selector dispatch and 1210
    # builder (including its separate selector -> wire ID dispatch).
    column_queries = 0
    queried_ids = set()
    for platform_type in range(19):
        cpu.mem_write(ctx, bytes(0x1000))
        words(ctx+0x1bc, 41)
        words(ctx+0x5cc, data, 4096)
        words(frame+8, platform_type)
        cpu.reg_write(UC_X86_REG_EBP, frame)
        cpu.reg_write(UC_X86_REG_EBX, ctx)
        cpu.reg_write(UC_X86_REG_ESP, sp)
        cpu.emu_start(0x63d5ee, 0x63d686, count=10000)
        assert cpu.reg_read(UC_X86_REG_EIP) == 0x63d686
        length = cpu.reg_read(UC_X86_REG_EAX)
        packet = bytes(cpu.mem_read(data, length))
        wire_id = struct.unpack('>I', packet[-4:])[0]
        if wire_id:
            assert packet == stream_columns_query(42, wire_id).encode()
            queried_ids.add(wire_id)
            column_queries += 1
        else:
            assert platform_type in (0,11,13,17,18)
    assert queried_ids == set(range(0x500,0x50e)).difference((0x503,)).union((0x1770,))
    wire_ids = list(range(0x500, 0x50e))+[0x1770, 0, 0xffffffff]
    result = dict(service_sha256=digest, column_request_matches=column_queries, hardware_accessed=False)
    for opcode, stride, item_descriptor, entry, endpoint in (
        (1200, 0x88, 0x41389, 0x63da65, 0x63db78), (1210, 0x8c, 0x51388, 0x63d74c, 0x63d7ea)):
        capacity = (0x2ee0-0x488-0x208)//stride
        passed = rejected = total_rows = 0
        for count in (0, 1, len(wire_ids), capacity, capacity+1):
            body = struct.pack('>BIIBII', 5, 4, (count+1)<<16|0x100, 2, 4, 77)
            for index in range(count):
                wire = wire_ids[index % len(wire_ids)]
                body += struct.pack('>BIIBII', 5, 4, item_descriptor, 2, 4, wire)
                for string in ((b'name\0extra', b'x'*127, bytes([0xe7]), b'', b'xx')[index%5], b'b'*66):
                    body += struct.pack('>BII', 0x14, len(string)+4, len(string))+string
                body += struct.pack('>BII', 2, 4, 0xffffffff-index)
                if opcode == 1210:
                    body += struct.pack('>BII', 2, 4, index)
            cpu.mem_write(ctx, bytes(0xd000))
            cpu.mem_write(data, body)
            words(ctx+0x438, len(body))
            words(ctx+0x440, 0, data)
            words(ctx+0x454, opcode)
            words(ctx+0x470, records, 0x2ee0-0x488)
            status = call(0x415a00, ctx, parsed)
            try:
                linux = decode_device_property(ServiceMessage(0x52, 42, 0, opcode, 0, body))
            except ServiceProtocolError:
                assert status != 0 and count > capacity
                rejected += 1
                continue
            assert status == 0 and len(linux) == count
            words(parsed+0x24, 1, records)
            words(frame+(8 if opcode == 1200 else 12), callback, 0)
            cpu.reg_write(UC_X86_REG_ESP, frame-0x200)
            cpu.reg_write(UC_X86_REG_EBP, frame)
            cpu.reg_write(UC_X86_REG_EDI, parsed)
            seen.clear()
            cpu.emu_start(entry, endpoint, count=100000)
            assert cpu.reg_read(UC_X86_REG_EIP) == endpoint
            if opcode == 1200:
                assert seen == [(row['platform_type'],row['value'],row['text_1'],row['text_2']) for row in linux]
                assert [row['wire_id'] for row in linux] == [wire_ids[i % len(wire_ids)] for i in range(count)]
            else:
                assert seen == [(row['column_id'],row['value_1'],row['value_2'],row['text_1'],row['text_2']) for row in linux]
            passed += 1
            total_rows += count
        result[str(opcode)] = dict(enumerations_matched=passed, callback_records_matched=total_rows,
                                   oversize_rejections_matched=rejected, maximum_records_in_usb_decoder=capacity)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = json.dumps(verify(args.service), indent=2)
    if args.output:
        args.output.write_text(result+'\n')
    print(result)
