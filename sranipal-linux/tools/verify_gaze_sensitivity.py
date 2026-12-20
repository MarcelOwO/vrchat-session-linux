#!/usr/bin/env python3
"""Replay eye camera property 2 against initialized, changing filter histories."""
import argparse
import hashlib
import json
import math
import struct
from pathlib import Path

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64
from unicorn.x86_const import (
    UC_X86_REG_RAX, UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8,
    UC_X86_REG_RIP, UC_X86_REG_RSP, UC_X86_REG_XMM1, UC_X86_REG_XMM2,
)


DLL_SHA256 = '0755f9261e8561e8aeccb53e40ce69443a6c31cd91a5bbf0f429c5a490ac6dc2'
FILTER_SIZE = 0x58
FILTER_COUNT = 18
GLOBAL_FACTOR = 0x11038
INNER_CONSTRUCTOR = 0x2b90
GET_DOUBLE = 0x4180
SET_DOUBLE = 0x41c0
SCALAR_STEP = 0x4ad0
DOUBLE = struct.Struct('<d')
UINT64 = struct.Struct('<Q')


def bits(value):
    return UINT64.unpack(DOUBLE.pack(value))[0]


class CameraReplay:
    base_memory = 0x20000000
    stack = 0x30000000
    stop = 0x40000000
    output = base_memory + 0x7f00

    def __init__(self, raw):
        with pefile.PE(data=raw) as pe:
            self.base = pe.OPTIONAL_HEADER.ImageBase
            self.uc = Uc(UC_ARCH_X86, UC_MODE_64)
            self.uc.mem_map(self.base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
            self.uc.mem_write(self.base, pe.get_memory_mapped_image())
            exports = {s.name:s.address for s in pe.DIRECTORY_ENTRY_EXPORT.symbols}
            assert exports[b'?GetParameter@EyeCameraModule@@UEAAHHPEAN@Z'] == GET_DOUBLE
            assert exports[b'?SetParameter@EyeCameraModule@@UEAAHHN@Z'] == SET_DOUBLE
        self.uc.mem_map(self.base_memory, 0x8000)
        self.uc.mem_map(self.stack, 0x10000)
        self.uc.mem_map(self.stop, 0x1000)
        # The scalar update only uses the low binary64 value of fabs.
        self.uc.mem_write(self.base + 0x1070, bytes.fromhex('66480f7ec0480fbaf03f66480f6ec0c3'))

    def call(self, rva, rcx, *, edx=0, r8=0, xmm1=0, xmm2=0):
        sp = self.stack + 0xff08
        self.uc.mem_write(sp, UINT64.pack(self.stop))
        for register, value in ((UC_X86_REG_RSP, sp), (UC_X86_REG_RCX, rcx), (UC_X86_REG_RDX, edx),
                                (UC_X86_REG_R8, r8), (UC_X86_REG_XMM1, xmm1), (UC_X86_REG_XMM2, xmm2)):
            self.uc.reg_write(register, value)
        self.uc.emu_start(self.base + rva, self.stop, count=10000)
        if self.uc.reg_read(UC_X86_REG_RIP) != self.stop:
            raise AssertionError(f'Original function {rva:#x} did not return')
        return self.uc.reg_read(UC_X86_REG_RAX)

    def construct(self, index):
        outer = self.base_memory + index * 0x2000
        inner = outer + 0x100
        bank = outer + 0x400
        self.uc.mem_write(outer + 0x10, UINT64.pack(inner))
        # malloc(0x630) returns this camera's reserved block. The constructor
        # itself executes the initialization loop and fills the six bank pointers.
        allocator = self.stop + 0x100 + 16*index
        self.uc.mem_write(allocator, b'\x48\xb8' + UINT64.pack(bank) + b'\xc3')
        self.uc.mem_write(self.base + 0xd1b8, UINT64.pack(allocator))
        assert self.call(INNER_CONSTRUCTOR, inner) == inner
        for group in range(6):
            assert self.uc.mem_read(inner + 0x78 + 8*group, 8) == UINT64.pack(bank + 3*group*FILTER_SIZE)
        return outer, inner, bank

    def state(self, camera):
        _, inner, bank = camera
        return (self.uc.mem_read(inner + 0x28, 1)[0],
                bytes(self.uc.mem_read(bank, FILTER_COUNT*FILTER_SIZE)))

    def prime(self, camera):
        _, _, bank = camera
        for i in range(FILTER_COUNT):
            slot = bank + i*FILTER_SIZE
            for value, timestamp in ((i+1., 1.), (i+2., 1.01)):
                self.call(SCALAR_STEP, slot, xmm1=bits(value), xmm2=bits(timestamp))
            assert self.uc.mem_read(slot + 0x38, 1) == b'\x01'
            assert self.uc.mem_read(slot + 0x50, 1) == b'\x01'

    def get(self, camera, parameter=2):
        self.uc.mem_write(self.output, b'unchange')
        status = self.call(GET_DOUBLE, camera[0], edx=parameter, r8=self.output)
        return status, bytes(self.uc.mem_read(self.output, 8))


def check_reset(bank, value_bits):
    # The 7 padding bytes after each flag have no defined initial value.
    for i in range(FILTER_COUNT):
        slot = bank[i*FILTER_SIZE:(i+1)*FILTER_SIZE]
        assert slot[:0x28] == struct.pack('<ddQdd', 120., 1., value_bits, 1., -1.)
        assert slot[0x28:0x39] == bytes(17) and slot[0x40:0x51] == bytes(17)


def verify(path):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != DLL_SHA256:
        raise ValueError('Unexpected EyeCameraModule.dll build')
    replay = CameraReplay(raw)
    camera = replay.construct(0)
    initial = bits(.007)
    assert replay.get(camera) == (0, UINT64.pack(initial))
    enabled, bank = replay.state(camera)
    assert enabled == 0
    check_reset(bank, initial)

    cases = (
        ('initial factor again', 2, bits(.007), 0, 'reset'),
        ('interior', 2, bits(.375), 0, 'reset'),
        ('same interior factor again', 2, bits(.375), 0, 'reset'),
        ('below zero', 2, bits(-.01), 1, 'unchanged'),
        ('positive infinity', 2, bits(math.inf), 1, 'unchanged'),
        ('negative infinity', 2, bits(-math.inf), 1, 'unchanged'),
        ('other selector', 3, bits(.25), 1, 'unchanged'),
        ('positive zero', 2, bits(0.), 0, 'reset'),
        ('negative zero', 2, bits(-0.), 0, 'reset'),
        ('smallest positive subnormal', 2, 1, 0, 'reset'),
        ('next double below one', 2, bits(math.nextafter(1., 0.)), 0, 'reset'),
        ('one', 2, bits(1.), 0, 'bypass'),
        ('one again', 2, bits(1.), 0, 'bypass'),
        ('next double above one', 2, bits(math.nextafter(1., math.inf)), 1, 'unchanged'),
        ('quiet NaN with payload', 2, 0x7ff8000000000042, 0, 'bypass'),
        ('negative quiet NaN with payload', 2, 0xfff8000000000007, 0, 'bypass'),
        ('finite recovery', 2, bits(.25), 0, 'reset'),
    )
    observations = []
    for name, selector, value, expected, effect in cases:
        replay.prime(camera)
        old_flag, old_bank = replay.state(camera)
        before = replay.get(camera)
        status = replay.call(SET_DOUBLE, camera[0], edx=selector, xmm2=value)
        flag, bank = replay.state(camera)
        assert status == expected, name
        assert replay.get(camera) == ((0, UINT64.pack(value)) if status == 0 else before), name
        if effect == 'reset':
            assert flag == 1, name
            check_reset(bank, value)
        else:
            assert flag == (old_flag if status else 0) and bank == old_bank, name
        observations.append(dict(case=name, argument_bits=f'{value:016x}', selector=selector,
                                 status=status, enabled=bool(flag), filter_history=effect))
    assert replay.get(camera, 3) == (1, b'unchange')
    second = replay.construct(1)
    assert replay.get(second) == (0, DOUBLE.pack(.25))
    flag, bank = replay.state(second)
    assert flag == 0
    check_reset(bank, bits(.25))
    replay.prime(camera)
    first_state = replay.state(camera)
    assert replay.call(SET_DOUBLE, second[0], edx=2, xmm2=bits(.75)) == 0
    assert replay.get(camera) == (0, DOUBLE.pack(.75)) and replay.state(camera) == first_state
    return {
        'artifact': 'EyeCameraModule.dll', 'sha256': DLL_SHA256,
        'export_inventory_evidence': 'ev_19e64da4621809912ce89387a4ada075b10ea4b281ed27e696b41b3bbcf9748a',
        'rvas': {'get_double': '0x4180', 'set_double': '0x41c0', 'reset_bank': '0x2b00',
                 'construct_camera_state': '0x2b90', 'shared_factor': '0x11038'},
        'initial_factor': .007, 'initial_filtered_output_enabled': False,
        'setter_cases': observations, 'other_selector_getter_preserves_output': True,
        'state_fields_checked_per_reset': '18 slots: frequency, both cutoffs, beta, previous time, both filtered/raw values and initialized flags',
        'two_camera_instances': 'The getter reads a shared factor. New camera state seeds the bank from it and begins bypassed. A write updates only the addressed bank and enabled flag.',
        'method': 'Hash-pinned x64 instructions for the camera constructor, getter, setter, state initializer and two scalar samples per slot before each set. Allocator and scalar fabs isolated.',
        'scope': 'Camera DLL property boundary with the emulator default floating-point environment. No runtime IPC, Windows application, clock, or headset participated.',
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(verify(args.dll), indent=2) + '\n')
