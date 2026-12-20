#!/usr/bin/env python3
"""Replay the original public clock calls and their matching ViveSR client wrappers."""
import argparse
import ctypes
import json
from pathlib import Path
import struct

from verify_sdk_callback_registration import BASE, BUILDS, STACK
from verify_sdk_eye_properties import CLIENT, capture_exchange, linked_machine

GET = ('SRanipal_GetSystemTime', 'ViveSR_GetParameterStruct', 0x10328)
UPDATE = ('SRanipal_UpdateTimeSync', 'ViveSR_SetParameterBool', 0x10338)
WORD_PAIRS = ((0, 0), (0xfffff, 0xfffff), (0x123456, 2),
              (0x80000000, 0), (0x76543210, 0x80000000), (0xffffffff, 7))


def signed_pack(low, high):
    return (ctypes.c_int32(high).value << 20) | ctypes.c_int32(low).value


def verify(directory, version):
    machine = linked_machine(directory, version, (GET, UPDATE))
    packets = capture_exchange(machine, lambda: reply)
    output = machine.alloc(8)
    complete = cold = 0
    padding = set()

    for connected in (False, True):
        machine.write(CLIENT + 0x16cb0, 'Q', int(connected))
        # Neither export requires SDK readiness or an enabled eye selector.
        for ready, enabled in ((0, 0), (0, 1), (1, 0), (1, 1)):
            machine.write(BASE + 0x16034, 'B', enabled)
            machine.write(BASE + 0x16a01, 'B', ready)
            machine.write(BASE + 0x16a20, 'BBB', ready, 0, ready)
            for camera in (0, 77, -1, 0x12345):
                machine.write(BASE + 0x16a14, 'i', camera)
                for status in (0, -2, 1023):
                    for low, high in WORD_PAIRS:
                        # Give the client packet's spare bytes a known pattern.
                        canary = 0x5a if enabled else 0xa5
                        machine.uc.mem_write(STACK-512, bytes([canary])*768)
                        # The SDK initializes its size local but leaves its time
                        # words at these distinct stack addresses untouched.
                        seed_low, seed_high = (low, high) if not connected else (0x11223344, 0x55667788)
                        machine.write(STACK+0x10, 'II', seed_low, seed_high)
                        machine.write(output, 'Q', 0xcccccccccccccccc)
                        reply = struct.pack('<iII', status, low, high)
                        packets.clear()
                        got = machine.call(GET[0], output)
                        if connected:
                            packet, = packets
                            assert len(packet) == 22
                            assert struct.unpack_from('<HHHH', packet, 6) == (19, camera & 0xffff, 16, 4)
                            assert packet[14:18] == bytes([canary])*4
                            padding.add(canary)
                            assert got == status
                            complete += 1
                        else:
                            assert not packets and got == -2
                            cold += 1
                        assert machine.read(output, 'q') == (signed_pack(low, high),)
                    reply = struct.pack('<i', status)
                    packets.clear()
                    got = machine.call(UPDATE[0])
                    if connected:
                        packet, = packets
                        assert len(packet) == 15
                        assert struct.unpack_from('<HHHHB', packet, 6) == (20, camera & 0xffff, 15, 0, 1)
                        assert got == status
                        complete += 1
                    else:
                        assert not packets and got == -2
                        cold += 1
    return {'version': version, 'sdk_sha256': BUILDS[version][0], 'client_sha256': BUILDS[version][1],
            'complete_reply_cases': complete, 'no_client_cases': cold,
            'getter_request_varied_with_stack_seed': len(padding) == 2}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('installer', type=Path)
    parser.add_argument('consumer', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    evidence = {
        'builds': [verify(args.installer, '1.3.0.8'), verify(args.consumer, '1.3.2.0')],
        'sdk_entry_evidence': {GET[0]: 'ev_39c2dad50177a480a0f89c0c2b8d1763dddf18afbc64f3da507e47fcd2c97d04',
                               UPDATE[0]: 'ev_0074755688e18cd1b52cc89eefc1bcc653382910a1d9be7b7c976aa7d1c8ecb8'},
        'routing': 'Stored camera ID at RVA 0x16a14, narrowed to 16 bits. Tested 0, 77, -1 and 0x12345 under all four seeded SDK-ready/eye-enabled combinations.',
        'getter': '22-byte command 19, property 16, type 4. Eight trailing request bytes have no input clock value; changing stack fill changed the request tail. Original client copies both 32-bit words on complete replies with status 0, -2 and 1023. SDK returns that status and builds signed int64 output by sign-extending each int32, shifting the high word left 20 and bitwise OR with the low word.',
        'word_cases': [{'low_hex': f'{low:08x}', 'high_hex': f'{high:08x}', 'output_int64': signed_pack(low, high)} for low, high in WORD_PAIRS],
        'no_client': 'Both return -2 without a request. The getter writes the combination of two untouched SDK stack words. Zero-seeded slots produce zero; other seeds produce the same signed combination as complete replies. There is no deterministic cold timestamp.',
        'update': '15-byte command 20, property 15, type 0, value byte 1. Complete replies return their supplied status.',
        'scope': 'Isolated original SDK and client instructions in Unicorn. The transport returns scripted complete responses. No hardware, real clocks, operating-system scheduling, truncated reply or null output-pointer behavior was measured.',
    }
    args.output.write_text(json.dumps(evidence, indent=2)+'\n')
