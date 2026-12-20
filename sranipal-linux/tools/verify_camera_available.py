"""Exercise the shipped EyeCameraModule property-14 getter in isolation."""
import argparse
import json
import struct
from pathlib import Path

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX, UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8, UC_X86_REG_RIP, UC_X86_REG_RSP
from verify_runtime_connection import load, execute


def verify(path):
    _, cpu, base, digest = load(path, {'0755f9261e8561e8aeccb53e40ce69443a6c31cd91a5bbf0f429c5a490ac6dc2'})
    obj, state, output, copy = (0x30002000, 0x30003000, 0x30004000, 0x30005000)
    cpu.mem_write(obj+16, struct.pack('<Q', state))
    cpu.mem_write(base+0xd150, struct.pack('<Q', copy))

    def copy_byte(machine, address, size, user):
        if address != copy:
            return
        if machine.reg_read(UC_X86_REG_R8) != 1:
            raise AssertionError('Unexpected copy length')
        machine.mem_write(machine.reg_read(UC_X86_REG_RCX),
                          bytes(machine.mem_read(machine.reg_read(UC_X86_REG_RDX), 1)))
        sp = machine.reg_read(UC_X86_REG_RSP)
        machine.reg_write(UC_X86_REG_RAX, output)
        machine.reg_write(UC_X86_REG_RIP, struct.unpack('<Q', machine.mem_read(sp, 8))[0])
        machine.reg_write(UC_X86_REG_RSP, sp+8)
    cpu.hook_add(UC_HOOK_CODE, copy_byte)
    for pointer in (0, obj):
        for flag in range(256):
            cpu.mem_write(state, bytes([flag]))
            cpu.mem_write(state+8, struct.pack('<Q', pointer))
            cpu.mem_write(output, b'xx')
            cpu.reg_write(UC_X86_REG_RCX, obj)
            cpu.reg_write(UC_X86_REG_RDX, 14)
            cpu.reg_write(UC_X86_REG_R8, output)
            result = execute(cpu, base+0x3ff0)
            expected = bytes((bool(pointer and flag),)) + b'x'
            if result != 0 or bytes(cpu.mem_read(output, 2)) != expected:
                raise AssertionError('Property predicate mismatch')
    return dict(sha256=digest, cases=512, parameter=14, mocked=['one-byte copy'], hardware_accessed=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(verify(args.dll), indent=2)+'\n')
