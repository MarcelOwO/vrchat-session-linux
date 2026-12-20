#!/usr/bin/env python3
"""Replay the Windows PRP subscription dispatcher, with device operations stubbed."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX,
                              UC_X86_REG_EDX, UC_X86_REG_ESI, UC_X86_REG_EBP,
                              UC_X86_REG_EIP, UC_X86_REG_ESP)

EXPECTED = '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'


def verify(path):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != EXPECTED:
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=raw)
    cpu = Uc(UC_ARCH_X86, UC_MODE_32)
    base = pe.OPTIONAL_HEADER.ImageBase
    cpu.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage+4095) & ~4095)
    cpu.mem_write(base, pe.get_memory_mapped_image())
    arena, stack = 0x20000000, 0x30000000
    cpu.mem_map(arena, 0x400000)
    cpu.mem_map(stack, 0x10000)
    request, result, sp = arena+0x1000, arena+0x2000, stack+0x8000
    trace = []

    def words(address, *values):
        cpu.mem_write(address, struct.pack('<'+'I'*len(values), *values))

    def boundary(machine, address, size, _):
        current = machine.reg_read(UC_X86_REG_ESP)
        resume, = struct.unpack('<I', machine.mem_read(current, 4))
        value = 0
        if address == 0x5fda10:
            value = 123
            machine.reg_write(UC_X86_REG_EDX, 456)
        elif address == 0x602560:
            trace.append(['unlock', machine.reg_read(UC_X86_REG_EDX)])
            value = unlock_status
        elif address == 0x603150:
            stream, = struct.unpack('<I', machine.mem_read(current+4, 4))
            assert machine.reg_read(UC_X86_REG_EDX) == 1
            trace.append(['subscribe', stream])
            value = subscription_status
        elif address == 0x602520:
            trace.append(['lock', machine.reg_read(UC_X86_REG_EDX)])
            value = lock_status
        elif address == 0x401d80:
            value = machine.reg_read(UC_X86_REG_ECX)
        machine.reg_write(UC_X86_REG_EAX, value)
        machine.reg_write(UC_X86_REG_ESP, current+4)
        machine.reg_write(UC_X86_REG_EIP, resume)

    for address in (0x5fda10, 0x602560, 0x603150, 0x602520, 0x5d1410, 0x4019d0, 0x4015b0, 0x401d80):
        cpu.hook_add(UC_HOOK_CODE, boundary, begin=address, end=address)
    cases = 0
    observed = {}
    for stream in range(1, 29):
        feature = {7:1000, 11:1002}.get(stream)
        for unlock_status in (0, 11):
            for subscription_status in (0, 5, 14):
                for lock_status in (0, 7):
                    words(request+4, stream)
                    words(result, 0xffffffff)
                    cpu.mem_write(sp, bytes(0x300))
                    words(sp+0x258, 1234, 5678)
                    for register, value in ((UC_X86_REG_EBX, arena), (UC_X86_REG_ESI, request),
                                            (UC_X86_REG_EBP, result), (UC_X86_REG_ESP, sp)):
                        cpu.reg_write(register, value)
                    trace.clear()
                    cpu.emu_start(0x60125c, 0x602307, count=10000)
                    assert cpu.reg_read(UC_X86_REG_EIP) == 0x602307
                    expected = [['subscribe', stream]]
                    status = subscription_status
                    if feature is not None:
                        expected = [['unlock', feature]]
                        if unlock_status:
                            status = unlock_status
                        else:
                            expected += [['subscribe', stream], ['lock', feature]]
                    assert trace == expected, (stream, trace, expected)
                    assert struct.unpack('<I', cpu.mem_read(result, 4))[0] == status
                    observed[stream] = feature
                    cases += 1
    lock_mapping = {}
    for logical_id in (1000,1001,1002):
        words(sp+0x10, logical_id)
        cpu.reg_write(UC_X86_REG_ESP, sp)
        cpu.emu_start(0x628806, 0x628892, count=100)
        assert cpu.reg_read(UC_X86_REG_EIP) == 0x628892
        lock_mapping[logical_id] = cpu.reg_read(UC_X86_REG_EBP)
    assert lock_mapping == {1000:1000, 1001:10002, 1002:1001}
    return dict(service_sha256=EXPECTED, original_dispatcher='0x601090',
                replay_range=['0x60125c','0x602307'], cases=cases,
                protected_prp_streams={str(k):v for k,v in observed.items() if v is not None},
                limited_image_sequence=['unlock logical 1002 (device 1001)', 'subscribe PRP 11', 'lock logical 1002 (device 1001)'],
                lock_attempted_after_rejected_subscription=True,
                lock_return_value_ignored_by_windows=True,
                lock_logical_to_device_ids=lock_mapping,
                original_lock_mapping_range=['0x628806','0x628892'],
                rea_evidence_ids=['ev_c42e5c8a757c25960e49eec2978b44f5315b372d22a15d06ab4c462d0a7ea716'],
                stubbed_boundaries=['device handle lookup','authorization','subscription','lock','logging','status conversion'],
                device_commands_transmitted=False,
                scope='Original per-subscription access selection, sequencing and error branches. Lower device operations are stubbed; this comparison does not establish the PRP-to-wire stream mapping. See platform-limited-image-subscription.json for that boundary. No hardware access.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    report = verify(args.service)
    args.output.write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps(report, indent=2))
