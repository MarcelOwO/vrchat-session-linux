#!/usr/bin/env python3
"""Run the Windows response dispatcher for each startup and control uint32 field."""
import argparse
import hashlib
import itertools
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_EBP, UC_X86_REG_EBX, UC_X86_REG_ESI, UC_X86_REG_EDI, UC_X86_REG_EIP, UC_X86_REG_ESP

from sranipal_linux.calibration import CalibrationReply
from sranipal_linux.calibration_results import decode_calibration_result
from sranipal_linux.eye_device_info import decode_unit_information
from sranipal_linux.device_properties import decode_device_property
from sranipal_linux.eye_capture import Packet, authorization_response, negotiated_protocol, protocol_upgrade_request, validate_protocol_response
from sranipal_linux.tobii_protocol import ServiceMessage


def verify_unit_info_acquisition(pe, cpu, stack):
    """Verify the ordinary successful acquisition route and its return gates.

    Only execute each caller's conditional branches following a dependency
    return. No device operation or access-control routine runs in this test.
    """
    base = pe.OPTIONAL_HEADER.ImageBase

    def expect(address, value):
        if pe.get_data(address - base, len(value)) != value:
            raise AssertionError(f'Unexpected startup instruction or constant at {address:#x}')

    def direct_call(address, target):
        expect(address, b'\xe8' + struct.pack('<i', target - address - 5))

    # Factory passes its on-connected callback when invoking virtual initialize.
    expect(0x6359be, b'\x68' + struct.pack('<I', 0x61a190))
    expect(0x6359c7, bytes.fromhex('ff5004'))
    expect(0x6dad94 + 4, struct.pack('<I', 0x63f260))
    direct_call(0x63f582, 0x63fb90)
    direct_call(0x63f58f, 0x63f990)
    expect(0x6db0ac, b'tracker_usb_ttp_t::unlock_ppu\0')
    direct_call(0x63f9cd, 0x40f8d0)
    expect(0x40f8d3, b'\x68' + struct.pack('<I', 1600))
    expect(0x63f5a5, bytes.fromhex('ffd0'))
    direct_call(0x61a1b7, 0x61b150)
    expect(0x61b16e, bytes.fromhex('ff500c'))
    expect(0x6dad94 + 12, struct.pack('<I', 0x63eec0))
    expect(0x6db164, b'tracker_usb_ttp_t::get_device_info\0')
    direct_call(0x63ef87, 0x40f910)
    expect(0x40f913, b'\x68' + struct.pack('<I', 1420))

    def stop_at(machine, address, size, _):
        machine.emu_stop()

    stops = (0x63f58f, 0x63f5a5, 0x63f5b0, 0x63f607, 0x61b179, 0x61b63b)
    hooks = [cpu.hook_add(UC_HOOK_CODE, stop_at, begin=address, end=address) for address in stops]
    try:
        cases = ((0x63f587, 0, 0x63f58f), (0x63f587, 1, 0x63f607),
                 (0x63f594, 0, 0x63f5a5), (0x63f594, 7, 0x63f607),
                 (0x63f5a7, 0, 0x63f5b0), (0x63f5a7, 2, 0x63f607),
                 (0x61b171, 0, 0x61b179), (0x61b171, 7, 0x61b63b))
        for caller, result, destination in cases:
            cpu.reg_write(UC_X86_REG_EAX, result)
            cpu.reg_write(UC_X86_REG_EBP, stack)
            cpu.reg_write(UC_X86_REG_ESP, stack - 256)
            cpu.mem_write(stack + 20, struct.pack('<II', 0x61a190, 0))
            cpu.emu_start(caller, 0, count=32)
            assert cpu.reg_read(UC_X86_REG_EIP) == destination
    finally:
        for hook in hooks:
            cpu.hook_del(hook)
    return dict(reference_sequence=['protocol negotiation', 'PPU check', 'on-connected unit information'],
                unit_information_opcode=1420, public_unit_info_call='0x61b16e',
                conditional_branch_matches=len(cases), hardware_accessed=False)


def verify(path):
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1':
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=raw)
    cpu = Uc(UC_ARCH_X86, UC_MODE_32)
    base = pe.OPTIONAL_HEADER.ImageBase
    cpu.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    cpu.mem_write(base, pe.get_memory_mapped_image())
    # Skip the Windows diagnostic logger on malformed inputs only.
    cpu.mem_write(0x401140, b'\xc3')
    ctx = 0x20000000
    cpu.mem_map(ctx, 0x20000)
    data, out, records = ctx + 0x1000, ctx + 0x4000, ctx + 0x8000
    stop, stack = ctx + 0x10000, ctx + 0x1f000

    def words(address, *values):
        cpu.mem_write(address, struct.pack('<' + 'I'*len(values), *values))

    def dispatch(opcode, payload):
        cpu.mem_write(ctx, bytes(0xb000))
        cpu.mem_write(data, payload)
        words(ctx+0x438, len(payload))
        words(ctx+0x440, 0, data)
        words(ctx+0x454, opcode)
        words(ctx+0x470, records, 8192)
        words(stack, stop, ctx, out)
        cpu.reg_write(UC_X86_REG_ESP, stack)
        cpu.emu_start(0x415a00, stop, count=100000)
        assert cpu.reg_read(UC_X86_REG_EIP) == stop
        return cpu.reg_read(UC_X86_REG_EAX) == 0

    # Run the Windows call site, including its own nine-element stack vector
    # and real builder, stopping before the USB submission method.
    device = ctx + 0xb100
    request_count = 0
    for identity in (1, 1024, 0xffffffff):
        words(device+0x1bc, identity-1)
        words(device+0x5cc, data, 4096)
        cpu.reg_write(UC_X86_REG_EBP, stack)
        cpu.reg_write(UC_X86_REG_ESP, stack-0x100)
        cpu.reg_write(UC_X86_REG_EBX, device)
        cpu.emu_start(0x63fbaf, 0x63fc2a, count=10000)
        assert cpu.reg_read(UC_X86_REG_EIP) == 0x63fc2a
        size = cpu.reg_read(UC_X86_REG_EAX)
        assert bytes(cpu.mem_read(data, size)) == protocol_upgrade_request(identity)[8:]
        request_count += 1

    versions = (*range(0x10000, 0x10009), 0, 0xffff, 0x10009, 0xffffffff)
    for version in versions:
        payload = struct.pack('>BII', 2, 4, version)
        assert dispatch(1000, payload)
        words(out+0x24, 1, records)
        cpu.reg_write(UC_X86_REG_ESI, out)
        cpu.reg_write(UC_X86_REG_EBX, device)
        cpu.emu_start(0x63fce1, 0x63fd56, count=50)
        assert cpu.reg_read(UC_X86_REG_EIP) == 0x63fd56
        assert cpu.reg_read(UC_X86_REG_EBX) == 0  # successful negotiation status
        original, = struct.unpack('<I', cpu.mem_read(device+0x1c4, 4))
        packet = Packet(0, 0x52, 1, 1000, payload, b'\0\0')
        assert original == negotiated_protocol(packet, response_profile='platform-service') == version
    matches = {}
    for opcode, values in ((1000, (65544,)), (1900, (1001, 0)), (1071, (0xffffffff,)), (3170, (2,))):
        cases = 0
        for tags in itertools.product((1, 2, 3), repeat=len(values)):
            payload = b''.join(struct.pack('>BII', tag, 4, value) for tag, value in zip(tags, values))
            if opcode == 1900:
                payload += struct.pack('>BII', 21, 13, 9) + b'challenge'
            accepted = dispatch(opcode, payload)
            if accepted:
                for index, expected in enumerate(values):
                    assert struct.unpack('<I', cpu.mem_read(records+0x208*index+8, 4))[0] == expected
                if opcode == 1900:
                    size, addr = struct.unpack('<II', cpu.mem_read(records+0x418, 8))
                    assert bytes(cpu.mem_read(addr, size)) == b'challenge'
            packet = Packet(0, 0x52, 1, opcode, payload, b'\0\0')
            try:
                if opcode == 1000:
                    validate_protocol_response(packet)
                elif opcode == 1900:
                    authorization_response(packet, 2)
                elif opcode == 1071:
                    assert decode_calibration_result(CalibrationReply(1, opcode, 0, payload)).per_eye_result == values[0]
                else:
                    assert decode_device_property(ServiceMessage(0x52, 1, 0, opcode, 0, payload)) == values[0]
                linux_accepted = True
            except ValueError:
                linux_accepted = False
            assert linux_accepted == accepted == all(tag == 2 for tag in tags), (opcode, tags)
            cases += 1
        matches[opcode] = cases
    units = ((b'serial', b'model', b'line', b'fw'),
             (b'serial\0unused', b'model\0\xff', b'', b'fw\0'),
             tuple(b'x'*n for n in (127, 63, 63, 127)),
             tuple(b'x'*n for n in (128, 64, 64, 128)),
             tuple(b'x'*n for n in (130, 67, 68, 140)))
    for values in units:
        payload = b''.join(struct.pack('>BII', 20, 4+len(value), len(value))+value for value in values)
        assert dispatch(1420, payload)
        words(out + 0x24, 4, records)
        output = ctx + 0xd000
        words(stack+8, output)
        cpu.reg_write(UC_X86_REG_EBP, stack)
        cpu.reg_write(UC_X86_REG_ESP, stack-0x100)
        cpu.reg_write(UC_X86_REG_EDI, out)
        cpu.emu_start(0x63f052, 0x63f15c, count=10000)
        assert cpu.reg_read(UC_X86_REG_EIP) == 0x63f15c
        decoded = decode_unit_information(payload, response_profile='platform-service')
        for field, offset, capacity in (('serial',0,128), ('model',128,64), ('line',192,64), ('firmware',256,128)):
            original = bytes(cpu.mem_read(output+offset, capacity)).partition(b'\0')[0]
            assert original == decoded[field].encode('ascii')
    return dict(sha256=digest, dispatcher='0x415a00', cases_by_opcode=matches,
                schema_id=1, accepted_wire_tag=2, unit_information_fields_matched=4*len(units),
                protocol_offer_matches=request_count, negotiated_version_matches=len(versions),
                unit_info_acquisition=verify_unit_info_acquisition(pe, cpu, stack), hardware_accessed=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = json.dumps(verify(args.service), indent=2)
    if args.output:
        args.output.write_text(result+'\n')
    print(result)
