#!/usr/bin/env python3
"""Compare advanced gaze-rate USB commands, replies and mode selection to Tobii 1.16.36.0."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_EBP, UC_X86_REG_EIP, UC_X86_REG_ESI, UC_X86_REG_ESP

from sranipal_linux.device_properties import decode_device_property, inspect_advanced_frequencies
from sranipal_linux.tobii_commands import advanced_output_frequency_query, advanced_output_frequencies_query, advanced_output_frequency_set
from sranipal_linux.tobii_protocol import ServiceMessage
from verify_tracking_state_events import verify as verify_notifications

EXPECTED = '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'


def verify(path, *, backend='python'):
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != EXPECTED:
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=raw)
    base = pe.OPTIONAL_HEADER.ImageBase
    cpu = Uc(UC_ARCH_X86, UC_MODE_32)
    cpu.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    cpu.mem_write(base, pe.get_memory_mapped_image())
    arena = 0x20000000
    cpu.mem_map(arena, 0x20000)
    buffer, result, record = arena + 0x1000, arena + 0x4000, arena + 0x8000
    stop, stack = arena + 0x10000, arena + 0x1f000

    def words(address, *values):
        cpu.mem_write(address, struct.pack('<' + 'I' * len(values), *values))

    def call(entry, *values):
        words(stack, stop, *values)
        cpu.reg_write(UC_X86_REG_ESP, stack)
        cpu.emu_start(entry, stop, count=100000)
        if cpu.reg_read(UC_X86_REG_EIP) != stop:
            raise AssertionError('Reference function did not return')
        return cpu.reg_read(UC_X86_REG_EAX)

    def parse(command, payload):
        cpu.mem_write(arena, bytes(0xb000))
        cpu.mem_write(buffer, payload or bytes(1))
        words(arena + 0x438, len(payload))
        words(arena + 0x440, 0, buffer)
        words(arena + 0x454, command)
        words(arena + 0x470, record, 0x2000)
        if call(0x415a00, arena, result):
            raise AssertionError(f'Reference response rejected for {command}')

    for address in (0x63a12f, 0x63a146):
        cpu.hook_add(UC_HOOK_CODE, lambda emu, *_: emu.emu_stop(), begin=address, end=address)
    requests = replies = selections = 0
    for identity in (1, 42, 0xffffffff):
        for address, builder in ((0x40f730, advanced_output_frequency_query), (0x40f710, advanced_output_frequencies_query)):
            length = call(address, identity, buffer, 4096, 0)
            assert bytes(cpu.mem_read(buffer, length)) == builder(identity, backend=backend).encode(backend=backend)
            requests += 1
        for mode, hz in ((0, 0), (7, 120), (0xffffffff, 0xfffffffe)):
            cmd = advanced_output_frequency_set(identity, mode, hz, backend=backend)
            length = call(0x40f750, identity, hz, mode, buffer, 4096)
            assert bytes(cpu.mem_read(buffer, length)) == cmd.encode(backend=backend)
            requests += 1
            parse(1650, cmd.payload)
            observed = struct.unpack('<II', cpu.mem_read(record + 8, 8))
            assert observed == decode_device_property(ServiceMessage(0x52, identity, 0, 1650, 0, cmd.payload),
                                                      backend=backend)
            replies += 1
    parse(1660, b'')
    for pairs in ((), ((2, 120),), ((3, 90), (7, 120), (9, 120)), ((0, 90), (2, 90)),
                  ((0xffffffff, 0xfffffffe), (1, 0))):
        for header in (0, 99):
            body = struct.pack('>BIIBII', 5, 4, ((len(pairs) + 1) << 16) | 0x100, 2, 4, header)
            body += b''.join(advanced_output_frequency_set(1, *pair, backend=backend).payload for pair in pairs)
            parse(1670, body)
            schema, _, count, pointer = struct.unpack('<4I', cpu.mem_read(record, 16))
            assert schema == 24 and count == len(pairs)
            original = tuple(struct.iter_unpack('<II', cpu.mem_read(pointer, count * 8))) if count else ()
            message = ServiceMessage(0x52, 1, 0, 1670, 0, body)
            decoded = decode_device_property(message, backend=backend)
            assert original == decoded == pairs
            replies += 1
            for wanted in (0, 60, 90, 120, 0xfffffffe):
                words(arena + 0x24, 1, record)
                cpu.reg_write(UC_X86_REG_ESI, arena)
                cpu.reg_write(UC_X86_REG_EBP, stack)
                words(stack + 8, wanted)
                cpu.emu_start(0x63a103, stop, count=1000)
                endpoint = cpu.reg_read(UC_X86_REG_EIP)
                assert endpoint in (0x63a146, 0x63a12f)
                mode = cpu.reg_read(UC_X86_REG_EAX) if endpoint == 0x63a146 else None
                advertised_count, selected = inspect_advanced_frequencies(message, wanted, backend=backend)
                assert advertised_count == count and selected == mode
                selections += 1
    notifications = verify_notifications(path, frequency_backend=backend)
    return dict(backend=backend, sha256=digest, usb_request_matches=requests, usb_response_matches=replies,
                empty_set_ack_accepted_by_reference=True,
                frequency_callback_bit_matches=notifications['frequency_callback_bit_matches'],
                mode_selection_matches=selections, hardware_accessed=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--backend', choices=('python', 'rust'), default='python')
    args = parser.parse_args()
    report = json.dumps(verify(args.service, backend=args.backend), indent=2)
    if args.output:
        args.output.write_text(report + '\n')
    print(report)
