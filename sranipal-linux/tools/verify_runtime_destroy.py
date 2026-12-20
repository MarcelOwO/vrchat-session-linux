"""Compare Linux context destruction with isolated ViveSR_Client instructions."""
import argparse
import json
import struct
from pathlib import Path
from unicorn import UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8, UC_X86_REG_R9, UC_X86_REG_RSP, UC_X86_REG_RIP
from verify_runtime_connection import CLIENT_HASH, execute, load
from sranipal_linux.runtime_connection import RegistrationBackend
from sranipal_linux.runtime_protocol import RuntimeRequestIds


def verify(path):
    _, cpu, base, digest = load(path, {CLIENT_HASH})
    reply_address = 0x30004000
    master = 0x30005000
    wire = []
    released = []

    def capture(machine, address, size, user):
        rva = address - base
        if rva == 0x2e90:
            length = machine.reg_read(UC_X86_REG_RDX)
            wire.append(bytes(machine.mem_read(machine.reg_read(UC_X86_REG_RCX), length)))
            machine.mem_write(machine.reg_read(UC_X86_REG_R8), struct.pack('<Q', reply_address))
            machine.mem_write(machine.reg_read(UC_X86_REG_R9), struct.pack('<I', 4))
        elif rva in (0x1750, 0xd504):
            released.append((rva, machine.reg_read(UC_X86_REG_RCX)))
        elif rva != 0xd4e0:
            return
        stack = machine.reg_read(UC_X86_REG_RSP)
        machine.reg_write(UC_X86_REG_RIP, struct.unpack('<Q', machine.mem_read(stack, 8))[0])
        machine.reg_write(UC_X86_REG_RSP, stack + 8)

    cpu.hook_add(UC_HOOK_CODE, capture)
    cases = 0
    for initial in (0, 32767, 65535):
        for status in (0, -1, 1022, 1036, -2147483648, 2147483647):
            wire.clear()
            released.clear()
            cpu.mem_write(base + 0x16cb0, struct.pack('<QI H', master, 55, initial))
            cpu.mem_write(reply_address, struct.pack('<i', status))
            original = execute(cpu, base + 0x4de0)
            class Channel:
                def send_request(self, packet):
                    if wire != [packet]:
                        raise AssertionError('Release request differs from original')
                def receive_callback(self, deadline):
                    return struct.pack('<Hi', (initial + 1) & 65535, status)

            backend = RegistrationBackend(Channel(), 55, 'linux')
            backend.ids = RuntimeRequestIds(initial)
            if backend.destroy_context() != original or original != status:
                raise AssertionError('Destroy result differs')
            if released != [(0xd504, reply_address), (0x1750, master), (0xd504, master)]:
                raise AssertionError('Unexpected release order')
            if any(cpu.mem_read(base + 0x16cb0, 8)):
                raise AssertionError('Original retained master pointer')
            wire.clear()
            if execute(cpu, base + 0x4de0) != backend.destroy_context() or wire:
                raise AssertionError('Repeat destroy differs')
            cases += 2
    return dict(client_sha256=digest, cases=cases, mocked=['request exchange', 'socket destruction', 'free', 'stack cookie'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client')
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(verify(args.client), indent=2) + '\n')
