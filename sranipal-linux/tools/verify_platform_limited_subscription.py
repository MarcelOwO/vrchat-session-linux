#!/usr/bin/env python3
"""Replay the platform service's limited-image callback through its wire builder."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EIP, UC_X86_REG_ESP

from sranipal_linux.tobii_commands import stream_subscribe

EXPECTED = '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'


def verify(path):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != EXPECTED:
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=raw)
    base, mapped = pe.OPTIONAL_HEADER.ImageBase, pe.get_memory_mapped_image()
    def word(address):
        return struct.unpack_from('<I', mapped, address-base)[0]
    # PRP selector 11 -> limited-image wrapper -> subscription callback.
    index = mapped[0x60382c-base+10]
    assert word(0x6037fc+4*index) == 0x60339c
    assert mapped[0x6033ab-base] == 0xe8
    assert 0x6033b0 + struct.unpack_from('<i', mapped, 0x6033ac-base)[0] == 0x622d00
    assert word(0x622d96) == 0x621430
    assert word(0x6dad94+0x78) == 0x63d3f0
    cpu = Uc(UC_ARCH_X86, UC_MODE_32)
    cpu.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage+4095) & ~4095)
    cpu.mem_write(base, mapped)
    cpu.mem_map(0, 4096)  # SEH storage; no Windows handler executes.
    arena = 0x20000000
    cpu.mem_map(arena, 0x40000)
    tracker, output, device = arena, arena+0x8000, arena+0x10000
    table, stop, stack = arena+0x2d000, arena+0x30000, arena+0x3f000
    captured, selectors = [], []
    def words(address, *values):
        cpu.mem_write(address, struct.pack('<'+'I'*len(values), *values))
    def boundary(machine, address, size, _):
        sp = machine.reg_read(UC_X86_REG_ESP)
        if address == 0x410e00:
            selectors.append(struct.unpack('<I', machine.mem_read(sp+8, 4))[0])
        else:
            destination, pointer, length, timeout, flags = struct.unpack('<5I', machine.mem_read(sp,20))
            assert timeout == 3000000 and flags == 0
            captured.append(bytes(machine.mem_read(pointer, length)))
            machine.reg_write(UC_X86_REG_EAX, status)
            machine.reg_write(UC_X86_REG_ESP, sp+20)
            machine.reg_write(UC_X86_REG_EIP, destination)
    for address in (0x410e00, 0x63fd80):
        cpu.hook_add(UC_HOOK_CODE, boundary, begin=address, end=address)
    cases = 0
    for canonical_table in (True, False):
        for identity in (1, 10, 0x12345678, 0xffffffff):
            for status in (0, 3, 0x20000505):
                cpu.mem_write(tracker, bytes(0x7000))
                words(tracker, 0x6dad94 if canonical_table else table)
                words(table+0x78, 0x63d3f0)
                words(device+0x1c150, tracker)
                words(tracker+0x1bc, identity-1)
                words(tracker+0x5cc, output, 4096)
                words(stack, stop, device)
                cpu.reg_write(UC_X86_REG_ESP, stack)
                captured.clear(); selectors.clear()
                cpu.emu_start(0x621430, stop, count=10000)
                assert cpu.reg_read(UC_X86_REG_EIP) == stop
                assert cpu.reg_read(UC_X86_REG_EAX) == status
                assert selectors == [14]
                assert captured == [stream_subscribe(identity, 0x50b, fields=()).encode()]
                cases += 1
    return dict(service_sha256=EXPECTED, cases=cases, prp_selector=11,
                wrapper='0x622d00', callback='0x621430', device_virtual_method='0x63d3f0',
                device_helper='0x63f8e0', builder='0x410e00', internal_selector=14,
                wire_stream='0x50b', opcode=1220, fields=[],
                original_callback_to_request_bytes_match=True,
                acknowledgment_status_preserved=True, device_commands_transmitted=False,
                rea_evidence_ids=[
                    'ev_73d17612e8119ca0ae5e315639da7e10d0126fc7eb71fa60ebcf79a2b9b63057',
                    'ev_da06ff8c6ce92161b1c88b6667a55a9228facbe45175cc9fcf02941d18e15084',
                    'ev_9c350e6eefdef8bd4b062d1fae291c030e25ea00ad6e61715bf9939b696baa20',
                    'ev_802d99b24a13d82ab20868def51a1be0a3246ee18a46a6b90587ba8ffb13b7f9'],
                scope='Static PRP dispatch selection and original limited-image callback through the original request builder. Device I/O is stubbed; live acceptance is unverified.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    result = verify(args.service)
    args.output.write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))
