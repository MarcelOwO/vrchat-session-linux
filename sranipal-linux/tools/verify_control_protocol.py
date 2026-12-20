#!/usr/bin/env python3
"""Replay negotiated-version branches at the original Tobii USB control entry points."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32
from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDI,
                              UC_X86_REG_EIP, UC_X86_REG_ESI, UC_X86_REG_ESP)

from sranipal_linux.control_protocol import UnsupportedControlProtocol, require_control_protocol


def verify(path):
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1':
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=raw)
    image, base = pe.get_memory_mapped_image(), pe.OPTIONAL_HEADER.ImageBase
    cpu = Uc(UC_ARCH_X86, UC_MODE_32)
    cpu.mem_map(base, (len(image) + 4095) & ~4095)
    cpu.mem_write(base, image)
    device = 0x20000000
    cpu.mem_map(device, 0x10000)
    # opcode, comparison, path that proceeds, first instruction after writing
    # the rejection status, device register, USB serializer call and target.
    checks = (
        (1031, 0x63c03e, 0x63c060, 0x63c04f, UC_X86_REG_EDI, 0x63c0c8, 0x40e8b0),
        (1032, 0x63bdce, 0x63bdf0, 0x63bddf, UC_X86_REG_EBX, 0x63be6b, 0x40e9d0),
        (1071, 0x63b76e, 0x63b790, 0x63b77f, UC_X86_REG_EDI, 0x63b7cf, 0x40eaf0),
        (1080, 0x63bafe, 0x63bb20, 0x63bb0f, UC_X86_REG_EBX, 0x63bba3, 0x40eb50),
        (1081, 0x63bc0e, 0x63bc30, 0x63bc1f, UC_X86_REG_EDI, 0x63bc98, 0x40ec50),
        (1470, 0x63c5ce, 0x63c5f0, 0x63c5df, UC_X86_REG_ESI, 0x63c6a6, 0x40fa50),
        (1490, 0x63e2d1, 0x63e2f3, 0x63e2e2, UC_X86_REG_EBX, 0x63e334, 0x40f8f0),
        (3160, 0x6361be, 0x6361e0, 0x6361cf, UC_X86_REG_EDI, 0x63624b, 0x40ef40),
        (3170, 0x636329, 0x63634c, 0x63633b, UC_X86_REG_ESI, 0x63638c, 0x40ef20),
    )
    matched = {}
    for opcode, address, proceed, rejected, register, call, builder in checks:
        instruction = bytes(cpu.mem_read(call, 5))
        assert instruction[0] == 0xe8 and call + 5 + struct.unpack('<i', instruction[1:])[0] == builder
        accepted = []
        for version in range(0x10000, 0x10009):
            cpu.mem_write(device+0x1c4, struct.pack('<I', version))
            cpu.reg_write(UC_X86_REG_ESP, device+0xff00)
            cpu.reg_write(UC_X86_REG_EAX, 0xffffffff)
            cpu.reg_write(register, device)
            cpu.emu_start(address, proceed, count=2)
            if cpu.reg_read(UC_X86_REG_EIP) == proceed:
                accepted.append(version)
            else:
                cpu.emu_start(cpu.reg_read(UC_X86_REG_EIP), rejected, count=3)
                assert cpu.reg_read(UC_X86_REG_EIP) == rejected and cpu.reg_read(UC_X86_REG_EAX) == 2
            try:
                require_control_protocol(version, opcode, eyes=1 if opcode == 1080 else 3)
            except UnsupportedControlProtocol:
                assert version not in accepted
            else:
                assert version in accepted
        matched[opcode] = dict(entry_gate=hex(address), command_builder=hex(builder), minimum=hex(min(accepted)))
    # The two camera-facing handlers move the returned platform error to ECX
    # before applying the Stream Engine status converter. Run these instructions.
    converted = {}
    for opcode, site in ((1031, 0x627498), (1470, 0x62fe79)):
        cpu.reg_write(UC_X86_REG_EDI, 2)
        cpu.reg_write(UC_X86_REG_ESP, device+0xff00)
        cpu.emu_start(site, site+7, count=12)
        assert cpu.reg_read(UC_X86_REG_EIP) == site+7
        assert cpu.reg_read(UC_X86_REG_ECX) == 2 and cpu.reg_read(UC_X86_REG_EAX) == 3
        converted[opcode] = cpu.reg_read(UC_X86_REG_EAX)
    return dict(sha256=digest, gates=matched, version_comparisons=len(checks)*9,
                unsupported_sdk_stream_errors=converted, hardware_accessed=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    report = json.dumps(verify(args.service), indent=2)
    if args.output:
        args.output.write_text(report+'\n')
    print(report)
