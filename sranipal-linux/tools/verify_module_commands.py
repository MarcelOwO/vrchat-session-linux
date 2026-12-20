"""Check lifecycle request bytes and lengths against the supplied ViveSR client."""
import argparse
import json
import struct
from pathlib import Path
from unicorn.x86_const import (UC_X86_REG_RCX, UC_X86_REG_RDX,
                               UC_X86_REG_RIP, UC_X86_REG_RSP, UC_X86_REG_R8)
from verify_runtime_connection import CLIENT_HASH, load
from sranipal_linux.runtime_protocol import ModuleCommand, module_command_request, module_link_request


def verify(path):
    _, cpu, base, digest = load(path, {CLIENT_HASH})
    cpu.mem_write(base + 0x16cb0, struct.pack('<Q', 1))
    calls = [(0x5170, 0x520c), (0x5240, 0x52dc), (0x5310, 0x53ac),
             (0x53e0, 0x547c), (0x54b0, 0x554c)]
    cases = 0
    for command, (entry, send) in zip(ModuleCommand, calls, strict=True):
        for initial in (0, 32767, 65535):
            for module in (-2147483648, -1, 1, 32768, 65536, 2147483647):
                cpu.mem_write(base + 0x16cbc, struct.pack('<H', initial))
                cpu.mem_write(base + 0x16cb8, struct.pack('<I', 67890))
                cpu.reg_write(UC_X86_REG_RSP, 0x20008008)
                cpu.reg_write(UC_X86_REG_RCX, module & 0xffffffff)
                cpu.emu_start(base + entry, base + send, count=100)
                size = cpu.reg_read(UC_X86_REG_RDX)
                if cpu.reg_read(UC_X86_REG_RIP) != base + send or size != 14:
                    raise AssertionError('Unexpected send boundary or size')
                original = bytes(cpu.mem_read(cpu.reg_read(UC_X86_REG_RCX), size))
                if original != module_command_request(67890, (initial+1)&65535, command, module):
                    raise AssertionError('Original lifecycle packet differs')
                cases += 1
    link_cases = 0
    for initial in (0, 32767, 65535):
        for source, destination, mode in ((1, 2, 1), (-1, 65536, 0), (32768, -2, -1)):
            cpu.mem_write(base + 0x16cbc, struct.pack('<H', initial))
            cpu.reg_write(UC_X86_REG_RSP, 0x20008008)
            cpu.reg_write(UC_X86_REG_RCX, source & 0xffffffff)
            cpu.reg_write(UC_X86_REG_RDX, destination & 0xffffffff)
            cpu.reg_write(UC_X86_REG_R8, mode & 0xffffffff)
            cpu.emu_start(base + 0x5580, base + 0x5622, count=100)
            size = cpu.reg_read(UC_X86_REG_RDX)
            if size != 14 or cpu.reg_read(UC_X86_REG_RIP) != base + 0x5622:
                raise AssertionError('Unexpected link request boundary')
            original = bytes(cpu.mem_read(cpu.reg_read(UC_X86_REG_RCX), size))
            if original != module_link_request(67890, (initial+1)&65535, source, destination, mode):
                raise AssertionError('Original module link differs')
            link_cases += 1
    return dict(client_sha256=digest, cases=cases, link_cases=link_cases, commands=[c.name for c in ModuleCommand],
                scope='Original client entry through transaction submission; transport and backend excluded')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(verify(args.client), indent=2)+'\n')
