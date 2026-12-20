#!/usr/bin/env python3
"""Replay camera-property exports through the original SDK and matching client."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn.x86_const import UC_X86_REG_R9

from verify_sdk_callback_registration import BASE, BUILDS, Machine

CLIENT = 0x190000000
PROPERTIES = (
    ('GetEyeParameter', 'ViveSR_GetParameterDouble', 0x10320, 19, 2, 3),
    ('SetEyeParameter', 'ViveSR_SetParameterDouble', 0x10388, 20, 2, 3),
    ('IsUserNeedCalibration', 'ViveSR_GetParameterBool', 0x10340, 19, 13, 0),
)


def linked_machine(directory, version, properties):
    sdk_hash, client_hash, (allocate, delete, cookie) = BUILDS[version]
    machine = Machine(directory / 'SRanipal.dll', sdk_hash)
    raw = (directory / 'ViveSR_Client.dll').read_bytes()
    if hashlib.sha256(raw).hexdigest() != client_hash:
        raise ValueError(f'Unexpected client build for {version}')
    client = pefile.PE(data=raw)
    client.relocate_image(CLIENT)
    machine.uc.mem_map(CLIENT, (client.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    machine.uc.mem_write(CLIENT, client.get_memory_mapped_image())
    exports = {item.name.decode(): item.address for item in client.DIRECTORY_ENTRY_EXPORT.symbols}
    for _, peer, slot, *_ in properties:
        machine.write(BASE + slot, 'Q', CLIENT + exports[peer])
    machine.hook(CLIENT + allocate, lambda size, *_: machine.alloc(size))
    copy = machine.alloc(16)
    machine.write(CLIENT + 0x10270, 'Q', copy)
    machine.hook(copy, machine.move)
    for offset in (delete, cookie):
        machine.hook(CLIENT + offset, lambda *_: None)

    return machine


def capture_exchange(machine, response_bytes):
    packets = []
    reply = machine.alloc(12)

    def exchange(request, size, response):
        packets.append(bytes(machine.uc.mem_read(request, size)))
        body = response_bytes()
        assert 4 <= len(body) <= 12
        machine.uc.mem_write(reply, body)
        machine.write(response, 'Q', reply)
        machine.write(machine.uc.reg_read(UC_X86_REG_R9), 'I', len(body))
        return 0

    machine.hook(CLIENT + 0x2e90, exchange)
    return packets


def verify(directory, version):
    sdk_hash, client_hash, _ = BUILDS[version]
    machine = linked_machine(directory, version, PROPERTIES)
    packets = capture_exchange(machine, lambda: struct.pack('<i', status) + reply_bytes)
    output = machine.alloc(8)
    cases = 0
    sentinel = b'ABCDEFGH'
    for connected, enabled, camera in ((False, True, 0), (True, False, 0),
                                       (True, True, 0), (True, True, 77), (True, True, -1)):
        machine.write(CLIENT + 0x16cb0, 'Q', int(connected))
        machine.write(BASE + 0x16034, 'B', int(enabled))
        machine.write(BASE + 0x16a14, 'i', camera)
        # Eye selector and SDK runtime flags remain clear, as after Release.
        for public, _, _, command, prop, kind in PROPERTIES:
            for status, factor in ((0, struct.pack('<d', 1.5)), (1011, bytes.fromhex('420000000000f87f')),
                                   (1023, struct.pack('<d', -.125))):
                payload = b'\x01' if kind == 0 else factor
                reply_bytes = payload if command == 19 else b''
                packets.clear()
                machine.uc.mem_write(output, sentinel)
                arg = output if command == 19 else int.from_bytes(payload, 'little')
                result = machine.call(public, arg)
                expected_status = 1034 if not enabled else status if connected else -2
                assert result == expected_status, (version, public, camera, result)
                expected_bytes = bytearray(sentinel)
                if enabled and connected:
                    packet, = packets
                    assert struct.unpack_from('<HhHH', packet, 6) == (command, camera, prop, kind)
                    if command == 20:
                        assert packet[14:] == payload
                    else:
                        expected_bytes[:len(payload)] = payload
                else:
                    assert not packets
                assert machine.uc.mem_read(output, 8) == expected_bytes
                cases += 1
    return {'version': version, 'sdk_sha256': sdk_hash, 'client_sha256': client_hash,
            'matched_cases': cases}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('installer', type=Path)
    parser.add_argument('consumer', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    builds = [verify(args.installer, '1.3.0.8'), verify(args.consumer, '1.3.2.0')]
    evidence = {'builds': builds, 'exports': [item[0] for item in PROPERTIES],
                'rea_sdk_entry_evidence': [
                    'ev_04af567f6988e2caa55551435508096a2b8a70ca147e4f0ff33dfb847614588f',
                    'ev_124845549c2509dd936404bfd6e03dde875531d750d2d987e05b48cd18c579ab',
                    'ev_778b7f9cab13169b78394d72448183d5604f2d5f0af4f349172977fb244f5739'],
                'method': 'Mapped and linked original SDK and client exports in Unicorn with seeded camera handle and client state. Replaced socket exchange, allocation/free, memcpy and security cookie helper. No device or Windows service.',
                'scope': 'Property forwarding, returned status and caller output for complete replies and absent client. No assumption about incomplete Windows transport replies or values a real camera returns.'}
    args.output.write_text(json.dumps(evidence, indent=2) + '\n')
