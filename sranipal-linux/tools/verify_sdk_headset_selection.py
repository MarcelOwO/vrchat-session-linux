#!/usr/bin/env python3
"""Replay the headset product comparison used by both Windows SDK builds."""
import argparse
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import (
    UC_X86_REG_BL, UC_X86_REG_R8, UC_X86_REG_R12, UC_X86_REG_RAX,
    UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_RSP,
)
from verify_dashboard_agreement import SDK, import_call, load_pe
from verify_runtime_eye_settings import branch, thunk
from verify_runtime_power_signal import BASE, RAM, SP, bounded, machine, returned


CONSUMER = 'ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7'


def write_string(uc, address, value):
    # Both inline and heap-backed MSVC std::string representations occur here.
    if len(value) < 16:
        storage, capacity = value.ljust(16, b'\0'), 15
    else:
        buffer = address + 0x100
        uc.mem_write(buffer, value + b'\0')
        storage, capacity = struct.pack('<QQ', buffer, 0), len(value)
    uc.mem_write(address, storage + struct.pack('<QQ', len(value), capacity))


def compare(path, digest):
    pe = load_pe(path, digest)
    assert branch(pe, 0x7284, b'\xe8') == 0x4080
    assert branch(pe, 0x427d, b'\x48\x8d\x15') == 0x108e0
    expected = pe.get_string_at_rva(0x108e0)
    assert expected == b'VIVE Pro'
    assert branch(pe, 0xad43, b'\xe8') == 0xb2e0
    import_call(pe, 0xb33a, 'HidD_GetProductString')
    assert branch(pe, 0xad9c, b'\xe8') == 0xdec2
    thunk(pe, 0xdec2, 'memcmp')
    assert pe.get_data(0xae0a, 8) == bytes.fromhex('84 db 0f 85 3f 02 00 00')
    uc = machine(pe)

    def memcmp(machine, address, size, context):
        count = machine.reg_read(UC_X86_REG_R8)
        left = bytes(machine.mem_read(machine.reg_read(UC_X86_REG_RCX), count))
        right = bytes(machine.mem_read(machine.reg_read(UC_X86_REG_RDX), count))
        returned(machine, (left > right) - (left < right))

    uc.hook_add(UC_HOOK_CODE, memcmp, begin=BASE+0xdec2, end=BASE+0xdec2)
    config, actual = RAM + 0x6000, RAM + 0x7000
    write_string(uc, config, expected)
    outcomes = {}
    for product in ('', 'VIVE', 'VIVE Pro', 'Vive Pro', 'VIVE Pro ', 'VIVE Pro Eye',
                    'VIVE Pro#1', 'VIVE Pro USB accessory'):
        write_string(uc, actual, product.encode('ascii'))
        uc.reg_write(UC_X86_REG_RAX, config)
        uc.reg_write(UC_X86_REG_R12, actual)
        uc.reg_write(UC_X86_REG_RSP, SP)
        bounded(uc, BASE + 0xad62, BASE + 0xadb2, 50)
        outcomes[product] = uc.reg_read(UC_X86_REG_BL) == 0
        assert outcomes[product] == (product.encode('ascii') == expected)
    return {'sha256': digest, 'accepted_by_product_comparison': outcomes}


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('installer_sdk', type=Path)
    cli.add_argument('module_sdk', type=Path)
    args = cli.parse_args()
    print(json.dumps({'installer': compare(args.installer_sdk, SDK),
                      'module': compare(args.module_sdk, CONSUMER),
                      'scope': 'Original product-name comparison with supplied candidate strings and a mocked CRT memcmp. Enumeration, HID reports and hardware are outside this replay.'}, indent=2))
