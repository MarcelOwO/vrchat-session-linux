#!/usr/bin/env python3
"""Replay Windows PPU startup and optional camera authorization with synthetic replies."""
import argparse
import base64
import hashlib
import itertools
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EIP, UC_X86_REG_ESP

from sranipal_linux.eye_capture import (Packet, _blob, _HMAC_KEY, _AUTH_TRAILER,
                                       authorization_challenge_request, authorization_response)
from sranipal_linux.ppu_access import decode_ppu_state, ppu_state_query, ppu_challenge, ppu_authorization
from sranipal_linux.tobii_commands import _typed_uint
from sranipal_linux.tobii_protocol import decode_service_message

EXPECTED = '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
CAMERA_EXPECTED = 'ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'


def verify(path, *, camera=None):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != EXPECTED:
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=raw)
    cpu = Uc(UC_ARCH_X86, UC_MODE_32)
    base = pe.OPTIONAL_HEADER.ImageBase
    cpu.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    cpu.mem_write(base, pe.get_memory_mapped_image())
    # The reference's SEH prologues use fs:[0]. No Windows handler executes.
    cpu.mem_map(0, 4096)
    arena = 0x20000000
    cpu.mem_map(arena, 0x40000)
    tracker, output = arena, arena + 0x8000
    ppu_reply, challenge_reply = arena + 0xa000, arena + 0xb000
    ppu_records, challenge_records = arena + 0xc000, arena + 0xe000
    challenge_bytes, parser, stop, stack = arena + 0x10000, arena + 0x20000, arena + 0x30000, arena + 0x3f000
    captured = []
    ack_result = 0

    def words(address, *values):
        cpu.mem_write(address, struct.pack('<' + 'I' * len(values), *values))

    def words_at(address, count):
        return struct.unpack('<' + 'I' * count, cpu.mem_read(address, 4 * count))

    def return_from_call(value=0, arguments=0):
        sp = cpu.reg_read(UC_X86_REG_ESP)
        destination, = words_at(sp, 1)
        cpu.reg_write(UC_X86_REG_EAX, value)
        cpu.reg_write(UC_X86_REG_ESP, sp + 4 + arguments)
        cpu.reg_write(UC_X86_REG_EIP, destination)

    def boundary(machine, address, size, _):
        if address in (0x63fe50, 0x63fd80):
            sp = machine.reg_read(UC_X86_REG_ESP)
            pointer, length, timeout, flags = words_at(sp + 4, 4)
            assert timeout == 3000000 and flags == 0
            encoded = bytes(machine.mem_read(pointer, length))
            message = decode_service_message(encoded)
            captured.append(encoded)
            if address == 0x63fd80:
                assert message.opcode in (1910, 1911)
                value = ack_result
            else:
                assert message.opcode in (1600, 1900)
                value = ppu_reply if message.opcode == 1600 else challenge_reply
            return_from_call(value, 16)
        elif address in (0x640e10, 0x401140, 0x5d1410, 0x640860):
            # Release synthetic reply objects and skip diagnostic formatting.
            return_from_call()
        elif address == 0x402b70:
            # Status-name logging maps the nonzero transport status. Preserve
            # failure without emulating the unrelated logger's string storage.
            value, = words_at(machine.reg_read(UC_X86_REG_ESP) + 4, 1)
            return_from_call(value or 7, 16)
        elif address == 0x402a70:
            return_from_call()

    hooked = (0x63fe50, 0x63fd80, 0x640e10, 0x401140, 0x5d1410, 0x640860, 0x402b70, 0x402a70)
    for address in hooked:
        cpu.hook_add(UC_HOOK_CODE, boundary, begin=address, end=address)

    def execute(address, args=(), this=0):
        words(stack, stop, *args)
        cpu.reg_write(UC_X86_REG_ESP, stack)
        cpu.reg_write(UC_X86_REG_ECX, this)
        cpu.emu_start(address, stop, count=500000)
        assert cpu.reg_read(UC_X86_REG_EIP) == stop, hex(cpu.reg_read(UC_X86_REG_EIP))
        return cpu.reg_read(UC_X86_REG_EAX)

    def parsed_reply(address, records, values, challenge=None):
        cpu.mem_write(address, bytes(0x40))
        cpu.mem_write(records, bytes(0x1000))
        words(address + 0x24, 3, records)
        for index, value in enumerate(values):
            words(records + index * 0x208, 1, 0, value)
        if challenge is not None:
            words(records + 0x410, 13, 0, len(challenge), challenge_bytes)
            cpu.mem_write(challenge_bytes, challenge or b'\0')

    state_cases = 0
    challenge_cases = 0
    # Exercise all branch combinations, non-Boolean nonzero flags, returned
    # feature/slot values and MD5 boundary lengths through the original helper.
    for first, third in itertools.product((0, 1, 0xffffffff), repeat=2):
        for feature in (0, 1001, 0xffffffff):
            for length in (0, 1, 16, 55, 56, 64, 65, 127, 1024):
                cpu.mem_write(tracker, bytes(0x7000))
                words(tracker + 0x5cc, output, 8192)
                parsed_reply(ppu_reply, ppu_records, (first, feature, third))
                challenge = bytes(index % 256 for index in range(length))
                parsed_reply(challenge_reply, challenge_records, (feature ^ 17, 3), challenge)
                payload = b''.join(map(_typed_uint, (first, feature, third)))
                state = decode_ppu_state(payload)
                captured.clear()
                assert execute(0x63f990, this=tracker) == 0
                expected = [ppu_state_query(1).encode()]
                if state.authorization_required:
                    expected += [ppu_challenge(2, feature).encode(),
                                 ppu_authorization(3, _typed_uint(feature ^ 17) + _typed_uint(3) + _blob(challenge)).encode()]
                    challenge_cases += 1
                assert captured == expected
                state_cases += 1

    # Compare typed uint acceptance with the original response dispatcher.
    typed_cases = 0
    for tags in itertools.product((1, 2, 3), repeat=3):
        payload = b''.join(struct.pack('>BII', tag, 4, value) for tag, value in zip(tags, (1, 1001, 0)))
        cpu.mem_write(parser, bytes(0x800))
        cpu.mem_write(challenge_bytes, payload)
        words(parser + 0x438, len(payload))
        words(parser + 0x440, 0, challenge_bytes)
        words(parser + 0x454, 1600)
        words(parser + 0x470, ppu_records, 8192)
        accepted = execute(0x415a00, (parser, ppu_reply)) == 0
        try:
            decode_ppu_state(payload)
            linux_accepted = True
        except ValueError:
            linux_accepted = False
        assert accepted == linux_accepted == all(tag == 2 for tag in tags)
        typed_cases += 1

    result = dict(service_sha256=EXPECTED, original_entrypoint='0x63f990',
                original_authorization='0x636620', state_and_request_matches=state_cases,
                original_hmac_md5_matches=challenge_cases, typed_state_matches=typed_cases,
                rea_evidence_ids=[
                    'ev_9e1001555e829af4fe367bd4c18d000af0534e90d3b429f17c3d285fc7b2c20f',
                    'ev_227a52527804b1fae596a2fef5d043d21e592ea2aecc8d09d8d5adf5a27ae580',
                    'ev_2122b95e44693099a199d73065c4e58199c78f83dd1afa4b977fb89b36660e20',
                    'ev_647b9a93d00eab7e4fcb935e0eb70d4f979c23eace5c2f07e148bca3b31accc5'],
                all_request_bytes_match=True, device_commands_transmitted=False,
                mocked_boundaries=['USB request/reply', 'reply release', 'diagnostic logging'],
                scope='Original startup branch, serializers and HMAC instructions with synthetic replies. Hardware acceptance and image authorization are unverified.')

    if camera is not None:
        raw_camera = camera.read_bytes()
        assert hashlib.sha256(raw_camera).hexdigest() == CAMERA_EXPECTED
        camera_pe = pefile.PE(data=raw_camera)
        # The startup worker passes this UTF-16 license to device_create_ex.
        envelope = camera_pe.get_memory_mapped_image()[0x16050:0x18000].decode('utf-16-le', errors='replace').split('\0')[0]
        license_key, _ = json.JSONDecoder().raw_decode(envelope)
        license_key = license_key['licenseKey']
        lock, = license_key['enables']['featureLocks']
        key = bytes.fromhex(lock['key'])
        process = license_key['conditions']['process']
        process_name, = process['names']
        public_key, = process['signatures']
        # 0x610513..0x6105b2: MD5 of signing key followed by lowercase UTF-16
        # process basename, without NUL. The supplied license identifies both.
        signing_key = base64.b64decode(public_key, validate=True)
        trailer = hashlib.md5(signing_key
                              + process_name.lower().encode('utf-16-le')).digest()
        assert key == _HMAC_KEY and trailer == _AUTH_TRAILER
        mappings = {}
        for logical_id in (1000, 1001, 1002):
            words(stack + 0x14, logical_id)
            cpu.reg_write(UC_X86_REG_ESP, stack)
            cpu.emu_start(0x628b3f, 0x628bcb, count=100)
            assert cpu.reg_read(UC_X86_REG_EIP) == 0x628bcb
            mappings[logical_id] = cpu.reg_read(UC_X86_REG_EAX)
        assert mappings == {1000: 1000, 1001: 10002, 1002: 1001}
        wire_id = mappings[lock['id']]
        key_address, trailer_address = arena + 0x12000, arena + 0x13000
        cpu.mem_write(key_address, key)
        cpu.mem_write(trailer_address, trailer)
        feature_cases = 0
        for returned_feature, slot, length in itertools.product(
                (wire_id, 77, 0xffffffff), (0, 3, 0xffffffff), (0, 1, 16, 55, 56, 64, 65, 127, 1024, 4096)):
            cpu.mem_write(tracker, bytes(0x7000))
            words(tracker + 0x5cc, output, 8192)
            challenge = bytes(index % 256 for index in range(length))
            parsed_reply(challenge_reply, challenge_records, (returned_feature, slot), challenge)
            captured.clear()
            assert execute(0x636620, (wire_id, key_address, len(key), trailer_address, len(trailer)), tracker) == 0
            payload = _typed_uint(returned_feature) + _typed_uint(slot) + _blob(challenge)
            packet = Packet(0, 0x52, 1, 1900, payload, b'\0\0')
            assert captured == [authorization_challenge_request(1)[8:],
                                authorization_response(packet, 2, response_profile='platform-service')[8:]]
            feature_cases += 1
        result['camera_authorization'] = dict(
            camera_sha256=CAMERA_EXPECTED, license_rva='0x16050',
            license_feature_id=lock['id'], device_feature_id=wire_id,
            original_mapping_range=['0x628b3f', '0x628bcb'],
            logical_to_device_ids=mappings, signing_key_bytes=len(signing_key),
            process_basename=process_name, trailer_matches=True,
            original_hmac_and_request_matches=feature_cases,
            original_authorization='0x636620',
            rea_evidence_ids=[
                'ev_9de21b6c4ab7025338095e7ecf546deedf3557351d15c58b7de4ad7a100bce37',
                'ev_a143e08276ea3a6b0d7e98be5f73c85347b3fa3c8310b86784b0d4272b8fef05',
                'ev_f2428466358e016fbfed753739cfa2c45cb35d70e92fe373f4df23043ad2b4e9',
                'ev_74348ab33e0336f85f6e10ca667f8d2038d0514ee57787d3c10d603ef193ebd8',
                'ev_700be6470a0f75a951d9c64434db17591ae9e0320fb5f00b0f02cce764b47e89'],
            scope='Feature ID translation instructions and complete challenge/HMAC/request builder. License key/trailer derived from the supplied camera license; Windows certificate lookup and license verification not emulated. No hardware I/O.')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable', type=Path)
    parser.add_argument('--camera', type=Path, help='Also compare the supplied EyeCameraDevice authorization')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = verify(args.executable, camera=args.camera)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))
