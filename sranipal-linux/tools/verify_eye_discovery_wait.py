#!/usr/bin/env python3
"""Replay the Windows eye discovery firmware-state wait with simulated time."""
import argparse
import json
from pathlib import Path
import struct

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import (
    UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_RBX, UC_X86_REG_RCX,
    UC_X86_REG_RDI, UC_X86_REG_RDX, UC_X86_REG_RIP, UC_X86_REG_RSI, UC_X86_REG_RSP,
)
from verify_dashboard_agreement import import_call, load_pe
from verify_runtime_power_signal import BASE, RAM, SP, bounded, machine


CONFIG = '57438fc018461e795c2770794e5b9c4f130d1cc373283237c7603f0397fae88f'
ENGINE = '480be64f6c8837efbe3f302db336de64d51f8084c280af96d7e509dd2911bfc9'
COUNTER = 0x34120


def cached_state(pe):
    """Exercise the successful getter's extraction from a ready engine device."""
    uc = machine(pe)
    device, output = RAM, RAM + 0xa000
    positive = 0
    for value in range(256):
        uc.mem_write(device + 0x8700, bytes([value]))
        uc.mem_write(output, b'\xaa' * 4)
        uc.reg_write(UC_X86_REG_RDI, device)
        uc.reg_write(UC_X86_REG_RBX, output)
        bounded(uc, BASE+0x13f121, BASE+0x13f130, 10)
        result, = struct.unpack('<I', uc.mem_read(output, 4))
        assert result == int(value != 0)
        positive += result
    return {'tested_cache_byte_values': 256, 'reported_active': positive, 'device_offset': '0x8700'}


def verify(root):
    pe = load_pe(root/'EyeDeviceConfiguration.dll', CONFIG)
    engine = load_pe(root/'tobii_stream_engine.dll', ENGINE)
    for site in (0x6c89, 0x6cb0):
        import_call(pe, site, 'tobii_get_firmware_upgrade_state')
    import_call(pe, 0x6cc4, 'Sleep')
    uc = machine(pe)
    assert struct.unpack('<i', uc.mem_read(BASE+COUNTER, 4))[0] == 20
    device, result = RAM+0x3000, RAM+0x4000

    def replay(name, reads, expected):
        events, delays = [], []
        before, = struct.unpack('<i', uc.mem_read(BASE+COUNTER, 4))

        def mock(machine, address, size, context):
            rva = address - BASE
            if rva in (0x6c89, 0x6cb0):
                assert machine.reg_read(UC_X86_REG_RCX) == device
                output = machine.reg_read(UC_X86_REG_RDX)
                value = reads[min(len(events), len(reads) - 1)]
                events.append(value)
                if value is not None:
                    machine.mem_write(output, struct.pack('<I', value))
                machine.reg_write(UC_X86_REG_EAX, 0 if value is not None else 8)
            elif rva == 0x6cc4:
                delays.append(machine.reg_read(UC_X86_REG_RCX))
            else:
                return
            machine.reg_write(UC_X86_REG_RIP, address + 6)

        hook = uc.hook_add(UC_HOOK_CODE, mock)
        try:
            uc.reg_write(UC_X86_REG_RSP, SP)
            uc.reg_write(UC_X86_REG_EBX, 0)  # prior discovery stages succeeded
            uc.reg_write(UC_X86_REG_RSI, result)
            uc.mem_write(SP+0x48, struct.pack('<Q', device))
            uc.mem_write(result, b'\xaa')
            bounded(uc, BASE+0x6c7b, BASE+0x6d23, 512)
        finally:
            uc.hook_del(hook)
        after, = struct.unpack('<i', uc.mem_read(BASE+COUNTER, 4))
        available = bool(uc.mem_read(result, 1)[0])
        assert (len(events), len(delays), after, available) == expected
        assert all(delay == 1000 for delay in delays)
        return {'trial': name, 'reads': len(events), 'sleep_ms': sum(delays),
                'budget_before': before, 'budget_after': after, 'available': available}

    trials = [
        replay('already idle', [0], (1, 0, 20, True)),
        replay('first read leaves output untouched on error', [None], (1, 0, 20, True)),
        replay('active then idle', [1, 0], (2, 1, 19, True)),
        replay('one read fails after an active reading', [1, None, 0], (3, 2, 17, True)),
        replay('active until remaining budget expires', [1], (18, 16, 0, True)),
        replay('same DLL instance after expiry', [1], (2, 0, -1, True)),
    ]
    return {'config_sha256': CONFIG, 'engine_sha256': ENGINE,
            'ready_engine_getter': cached_state(engine), 'success_path': trials,
            'scope': 'The ready engine getter uses seeded device memory. The discovery loop uses scripted getter results and a simulated Sleep. USB, earlier discovery stages, and firmware maintenance are outside this replay.'}


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('device_directory', type=Path)
    print(json.dumps(verify(cli.parse_args().device_directory), indent=2))
