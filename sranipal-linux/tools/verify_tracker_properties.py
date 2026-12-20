#!/usr/bin/env python3
"""Compare public tracker-property reads to the Windows request, parser and consumer."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_32
from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_EBP, UC_X86_REG_EBX,
                               UC_X86_REG_EDI, UC_X86_REG_EIP, UC_X86_REG_ESI, UC_X86_REG_ESP)

from sranipal_linux.tracker_properties import decode_tracker_properties, tracker_properties_query, tracker_properties_supported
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
    cpu.mem_write(0x401140, b'\xc3')  # Disable only diagnostic text on rejection.
    arena = 0x20000000
    cpu.mem_map(arena, 0x20000)
    records, packet, reply, output = (arena + offset for offset in (0x2000, 0x8000, 0xb000, 0xc000))
    frame, stack, stop = arena + 0x16000, arena + 0x1b000, arena + 0x1d000

    def words(location, *values):
        cpu.mem_write(location, struct.pack('<'+'I'*len(values), *values))

    def call(entry, *args):
        words(stack, stop, *args)
        cpu.reg_write(UC_X86_REG_ESP, stack)
        cpu.emu_start(entry, stop, count=1000000)
        assert cpu.reg_read(UC_X86_REG_EIP) == stop
        return cpu.reg_read(UC_X86_REG_EAX)

    def stop_here(machine, address, size, user):
        machine.emu_stop()

    def branch(entry, ends):
        hooks = [cpu.hook_add(UC_HOOK_CODE, stop_here, begin=end, end=end) for end in ends]
        try:
            cpu.emu_start(entry, stop, count=1000000)
            destination = cpu.reg_read(UC_X86_REG_EIP)
            assert destination in ends
            return destination
        finally:
            for hook in hooks:
                cpu.hook_del(hook)

    def property_field(identity, raw_value):
        return struct.pack('>BIIBIIBII', 5,4,0x22710,2,4,identity,20,4+len(raw_value),len(raw_value)) + raw_value

    requests = (1, 65535, 0xffffffff)
    for identity in requests:
        length = call(0x40f0d0, identity, packet, 4096, 0)
        assert bytes(cpu.mem_read(packet, length)) == tracker_properties_query(identity).encode()
    for version in range(65536, 65545):
        words(arena + 0x1c4, version)
        cpu.reg_write(UC_X86_REG_EDI, arena)
        target = branch(0x63e851, (0x63e85d, 0x63e873))
        assert (target == 0x63e873) == tracker_properties_supported(version)

    record_slots = (
        ('integration_type',0x00,0x78), ('field_1',0x7c,0x80), ('platform_type',0x84,0xfc),
        ('sub_platform_type',0x100,0x178), ('field_5',0x17c,0x180), ('field_7',0x184,0x188),
        ('lot_id',0x18c,0x1d0), ('integration_id',0x1d4,0x218),
        ('calibration_version',0x21c,0x2b0), ('calibration_date',0x2b4,0x348))
    examples = [
        [], [(0,b'')], [(3,b'VR4U2P2')],
        [(0,b'integration'), (3,b'platform'), (4,b'sub'), (8,b'lot'), (9,b'id'), (10,b'v'), (11,b'date')],
        [(0,b'first'), (2,b'ignored'), (0,b'second\0trailing'), (6,b'unknown'), (999,b'ignore\xff')],
        [(3,b'm'*120), (4,b' '*300), (8,b'x'*119), (9,b'y'*65), (10,b'z'*122), (11,b'\xff')],
        [(1,b'true'), (5,b'false'), (7,b'false'), (1,b'false'), (5,b'true'), (7,b'true')],
        [(1,b'bad')], [(5,b'True')], [(7,b'true!')],
    ]
    accepted = rejected = integration_checks = 0
    for fields in examples:
        body = b''.join(property_field(key, value) for key, value in fields)
        message = ServiceMessage(0x52, 1, 0, 1330, 0, body)
        cpu.mem_write(arena, bytes(0xd000))
        cpu.mem_write(packet, body or bytes(1))
        words(arena + 0x438, len(body))
        words(arena + 0x440, 0, packet)
        words(arena + 0x454, 1330)
        words(arena + 0x470, records, 0x5000)
        assert call(0x415a00, arena, reply) == 0
        words(reply + 0x24, 1, records)
        cpu.mem_write(output, bytes([0x55])*0x34c)
        cpu.reg_write(UC_X86_REG_EBX, output)
        cpu.reg_write(UC_X86_REG_ESI, reply)
        cpu.reg_write(UC_X86_REG_EBP, frame)
        cpu.reg_write(UC_X86_REG_ESP, stack)
        result = branch(0x63e9e6, (0x63ee53,0x63ed3e,0x63ed96,0x63edd3))
        if result != 0x63ee53:
            try:
                decode_tracker_properties(message)
            except ServiceProtocolError:
                rejected += 1
                continue
            raise AssertionError('Linux accepted invalid property')
        observed = {}
        for name, offset, present in record_slots:
            if not struct.unpack('<I',cpu.mem_read(output + present,4))[0]:
                continue
            if name.startswith('field_'):
                value = bool(struct.unpack('<I',cpu.mem_read(output + offset,4))[0])
            else:
                value = bytes(cpu.mem_read(output + offset,present-offset)).partition(b'\0')[0].decode('latin-1')
            observed[name] = value
        assert observed == decode_tracker_properties(message)
        cpu.reg_write(UC_X86_REG_EAX, 0)
        cpu.reg_write(UC_X86_REG_EBX, output)
        route = branch(0x61b22c, (0x61b239,0x61b28f))
        assert (route == 0x61b28f) == ('integration_type' in observed)
        integration_checks += 1
        accepted += 1
    from sranipal_linux.tracker_properties import tracker_text_fields
    for opcode in (1330, 1490):
        for count in (0, 1, 82, 83):
            records_in = [(99,b'X'*130+b'\0') for _ in range(count)]
            body = b''.join(property_field(*record) for record in records_in)
            cpu.mem_write(arena, bytes(0x1000))
            large_packet = arena + 0xe000
            cpu.mem_write(large_packet, body or b'\0')
            words(arena + 0x438, len(body))
            words(arena + 0x440, 0, large_packet)
            words(arena + 0x454, opcode)
            words(arena + 0x470, records, 0x2ee0-0x488)
            # Original diagnostic routines on insufficient arena capacity.
            cpu.mem_write(0x5d1410, b'\x31\xc0\xc3')
            cpu.mem_write(0x410fa0, b'\xc3')
            status = call(0x415a00, arena, reply)
            try:
                decoded = tracker_text_fields(body)
            except ValueError:
                assert status != 0 and count == 83
            else:
                assert status == 0 and count <= 82
                original_count, pointer = struct.unpack('<II', cpu.mem_read(records+8, 8))
                assert original_count == len(decoded) == count
                for index, (key, text) in enumerate(decoded):
                    slot = pointer + 124*index
                    assert struct.unpack('<I', cpu.mem_read(slot, 4))[0] == key
                    assert bytes(cpu.mem_read(slot+4, 120)).partition(b'\0')[0] == text.encode('ascii')
    return dict(sha256=digest, opcode=1330, shared_fields_maximum=82, record_capacity_cases=8, supported_protocol_floor=65540, version_branches=9,
                request_matches=len(requests), complete_property_records=accepted,
                invalid_boolean_rejections=rejected, mandatory_integration_type_branches=integration_checks,
                hardware_accessed=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    report = json.dumps(verify(args.executable), indent=2)
    if args.output:
        args.output.write_text(report+'\n')
    print(report)
