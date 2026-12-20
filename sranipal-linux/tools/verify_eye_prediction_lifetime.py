#!/usr/bin/env python3
"""Check original eye predictor histories across Start/Stop/Release offline.

The original numerical and lifecycle instructions execute in Unicorn. Model
creation/load/destruction are controlled stubs. No device or process starts.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import numpy as np
from unicorn import UC_HOOK_CODE

from eye_oracle import EXPECTED_SHA256, EyeOracle


class LifecycleOracle(EyeOracle):
    MODULE, CONFIG, MODEL = 0x20003200, 0x20003400, 0x20003700

    def __init__(self, dll, version):
        super().__init__(dll, version=version)
        self.calls = {"create": 0, "load": 0, "destroy": 0}
        self.pointer_offset = 0x10 if version == 1 else 0x18
        self.uc.mem_write(self.MODULE + 0x10, struct.pack('<Q', self.CONFIG))
        self.uc.mem_write(self.CONFIG + (0x90 if version == 1 else 0x98),
                          struct.pack('<Q', self.OBJECT))
        for offset, value in ((self.pointer_offset + 8, b'graph.json'),
                              (self.pointer_offset + 40, b'weights.params')):
            self.uc.mem_write(self.CONFIG + offset, value + b'\0')
            self.uc.mem_write(self.CONFIG + offset + 16, struct.pack('<QQ', len(value), 15))
        sites = ((0x3cf8, 'create'), (0x3d82, 'load'), (0x3e64, 'destroy')) if version == 1 else (
            (0xde18, 'create'), (0xdea2, 'load'), (0xdf84, 'destroy'))
        names = {self.base + offset: name for offset, name in sites}

        def stub(cpu, address, size, _):
            name = names[address]
            self.calls[name] += 1
            if name != 'create':
                assert cpu.reg_read(self.reg.UC_X86_REG_RCX) == self.MODEL
            cpu.reg_write(self.reg.UC_X86_REG_RAX, self.MODEL if name == 'create' else 0)
            cpu.reg_write(self.reg.UC_X86_REG_RIP, address + size)

        for address in names:
            self.uc.hook_add(UC_HOOK_CODE, stub, begin=address, end=address)

    def lifecycle(self, operation):
        entries = {1: {'start': 0x3c80, 'stop': 0x3da0, 'release': 0x3bf0},
                   2: {'start': 0xdda0, 'stop': 0xdec0, 'release': 0xdd10}}
        previous = bytes(self.uc.mem_read(self.CONFIG, 0x1c8))
        numerical = self.state()
        self._invoke(entries[self.version][operation], rcx=self.MODULE)
        assert self.uc.reg_read(self.reg.UC_X86_REG_RAX) == 0
        expected = bytearray(previous)
        if operation != 'release':
            struct.pack_into('<Q', expected, self.pointer_offset, self.MODEL if operation == 'start' else 0)
        assert bytes(self.uc.mem_read(self.CONFIG, len(expected))) == expected
        assert self.state() == numerical


def verify(dll):
    rows = []
    for version in (1, 2):
        uninterrupted = EyeOracle(dll, version=version)
        resumed = LifecycleOracle(dll, version)
        resumed.lifecycle('start')
        rng = np.random.default_rng(20261114)
        digest = hashlib.sha256()
        for frame in range(120):
            if frame in (12, 47, 93):
                for operation in ('stop', 'stop', 'release', 'start', 'release'):
                    resumed.lifecycle(operation)
            raw = rng.uniform(.01, .99, 5)
            raw[0] = 0 if 65 <= frame < 80 else .9
            expected = uninterrupted.step(raw)
            actual = resumed.step(raw)
            assert expected == actual and uninterrupted.state() == resumed.state(), (version, frame)
            digest.update(struct.pack('<' + 'f' * len(actual), *actual))
        resumed.lifecycle('stop')
        assert resumed.calls == {'create': 4, 'load': 4, 'destroy': 4}
        rows.append({'version': version, 'frames': 120, 'stop_start_cycles': 3,
                     'model_stub_calls': resumed.calls, 'entire_numerical_state_unchanged_by_lifecycle': True,
                     'outputs_and_numerical_state_equal_uninterrupted': True,
                     'outputs_sha256': digest.hexdigest()})
    return {'artifact_sha256': EXPECTED_SHA256, 'cases': rows, 'frames_compared': 240,
            'method': 'Original Start/Stop/Release and numerical instructions; model calls stubbed.',
            'limitations': ['Synthetic raw model outputs; no model inference or Windows worker thread.',
                            'Initial and destructor are statically audited separately, not executed here.',
                            'Config/logger pointer is synthetic; no files or logging services are opened.']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dll', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(verify(args.dll), indent=2) + '\n')
    print('Verified 240 frames through original eye predictor lifecycle')
