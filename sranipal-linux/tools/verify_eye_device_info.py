"""Compare the platform USB property decoder with the installer's x86 parser."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_EBP, UC_X86_REG_EDI,
                               UC_X86_REG_EIP, UC_X86_REG_ESI, UC_X86_REG_ESP)

from sranipal_linux.eye_device_info import PLATFORM_INFO_KEYS, parse_device_info
from sranipal_linux.eye_capture import ProtocolError
from verify_device_info_query import EXPECTED


def verify(path):
    image = path.read_bytes()
    if hashlib.sha256(image).hexdigest() != EXPECTED:
        raise ValueError('Unexpected Tobii service build')
    pe = pefile.PE(data=image)
    vm = Uc(UC_ARCH_X86, UC_MODE_32)
    vm.mem_map(pe.OPTIONAL_HEADER.ImageBase, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    vm.mem_write(pe.OPTIONAL_HEADER.ImageBase, pe.get_memory_mapped_image())
    source, record, stack, stop = 0x20000000, 0x20002000, 0x30000000, 0x40000000
    vm.mem_map(source, 0x4000)
    vm.mem_map(stack, 0x10000)
    vm.mem_map(stop, 4096)
    core = [b'/hw/platformtype=VR4U2P2', b'/fw/t2serverversion=3.4.0-ee6bcb43',
            b'/fw/fwversion=2.41.0-942e3e4']
    cases = {
        'three_required_properties': core,
        'upgrade_protocol': [*core, b'/fw/upgradeprotocolversion=1'],
        'other_records_and_reordering': [b'header', b'', core[2], b'/other=unused',
                                         core[1], b'/other=second=value', core[0]],
        'unrecognized_vendor_field': [core[0], b'/vendor/data=\xe9', *core[1:]],
        'value_includes_equals': [b'/fw/upgradeprotocolversion=version=1', *reversed(core)],
        'different_server_build': [core[0], b'/fw/t2serverversion=3.5.0-other-build', core[2]],
        'absent_server_build': [core[0], core[2]],
    }
    for name, rows in cases.items():
        payload = b'\n'.join(rows) + b'\n'
        vm.mem_write(source, payload.ljust(1024, b'\0'))
        vm.mem_write(record, b'\xaa' * 2048)
        sp = stack + 0xf000
        vm.mem_write(sp, struct.pack('<III', stop, source, record))
        vm.reg_write(UC_X86_REG_ESP, sp)
        vm.emu_start(0x40bb00, stop, count=50000)
        if vm.reg_read(UC_X86_REG_EIP) != stop:
            raise AssertionError(f'Original parser did not finish: {name}')
        reference = {}
        for index, key in enumerate(PLATFORM_INFO_KEYS):
            raw = bytes(vm.mem_read(record + index * 512, 512)).split(b'\0', 1)[0]
            if raw:
                reference[key] = raw.decode('ascii')
        response = bytes(20) + struct.pack('<I', len(payload)) + payload
        if parse_device_info(response, response_profile='platform-service') != reference:
            raise AssertionError(f'Property values differ: {name}')
    # Execute the reference query, parser and caller's version comparison.
    # Stop at the branch destinations, before either configures a device.
    expected_firmware = 0x6d70a0
    if pe.get_string_at_rva(expected_firmware - pe.OPTIONAL_HEADER.ImageBase) != b'2.41.0-942e3e4':
        raise AssertionError('Unexpected embedded reference firmware version')
    startup_cases = {key:cases[key] for key in ('three_required_properties', 'different_server_build', 'absent_server_build')}
    startup_cases['different_firmware'] = [*core[:2], b'/fw/fwversion=2.99.0-other']
    startup_path = []
    response = b''
    transfers = []
    def stub(cpu, address, size, context):
        if address in (0x40ad0b, 0x40ad65):
            startup_path.append(address == 0x40ad65)
            cpu.emu_stop()
            return
        sp = cpu.reg_read(UC_X86_REG_ESP)
        ret, = struct.unpack('<I', cpu.mem_read(sp, 4))
        if address == 0x409720:
            setup, actual = struct.unpack('<II', cpu.mem_read(sp+8, 8))
            direction, request, value, index, length, buf = struct.unpack('<BBHHHI', cpu.mem_read(setup,12))
            transfers.append((direction, request, value, index, length))
            if direction == 0xc1:
                cpu.mem_write(buf, response)
                length = len(response)
            cpu.mem_write(actual, struct.pack('<I', length))
            cpu.reg_write(UC_X86_REG_EAX, 0)
        cpu.reg_write(UC_X86_REG_ESP, sp+4)
        cpu.reg_write(UC_X86_REG_EIP, ret)
    for address in (0x409720, 0x401140, 0x40a730, 0x40ad0b, 0x40ad65):
        vm.hook_add(UC_HOOK_CODE, stub, begin=address, end=address)
    outcomes = {}
    for name, rows in startup_cases.items():
        payload = b'\n'.join(rows) + b'\n'
        response = bytes(20) + struct.pack('<I', len(payload)) + payload
        bp = stack + 0xf000
        vm.mem_write(bp-0x900, bytes(0x900))
        vm.reg_write(UC_X86_REG_EBP, bp)
        vm.reg_write(UC_X86_REG_ESP, bp-0x900)
        vm.reg_write(UC_X86_REG_EDI, expected_firmware)
        vm.reg_write(UC_X86_REG_ESI, record)
        startup_path.clear()
        transfers.clear()
        vm.emu_start(0x40acaa, stop, count=50000)
        try:
            parse_device_info(response, response_profile='platform-service')
            accepted = True
        except ProtocolError:
            accepted = False
        if startup_path != [accepted] or transfers != [(0x41,48,0,0,24),(0xc1,48,0,0,512)]:
            raise AssertionError(f'Startup metadata comparison differs: {name}')
        outcomes[name] = accepted
    return {'service_sha256':EXPECTED, 'parser_rva':'0xbb00', 'matching_cases':list(cases),
            'startup_firmware_comparison':outcomes, 'startup_query_rva':'0xacb4',
            'scope':'Bounded synthetic metadata, original query, parser and startup firmware comparison. USB and logging stubbed. Hardware not exercised.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.service), indent=2))
