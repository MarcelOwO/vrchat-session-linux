#!/usr/bin/env python3
"""Check retained lip histories through the original Start/Stop entry points.

Only module lifecycle and numeric instructions execute in Unicorn. Model
construction, loading and destruction are stubs; no Windows process or camera
is opened. This does not establish Windows camera-reconnect scheduling.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import numpy as np
from unicorn import UC_HOOK_CODE

from lip_oracle import EXPECTED_SHA256, LipOracle
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1


class LifecycleOracle(LipOracle):
    MODULE, MODEL, VTABLE = 0x20003100, 0x20003200, 0x20003300

    def __init__(self, dll, version):
        super().__init__(dll, version)
        self.calls = {"create": 0, "load": 0, "destroy": 0}
        self.uc.mem_write(self.MODULE + 0x10, struct.pack("<Q", self.STATE))
        self.uc.mem_write(self.MODEL, struct.pack("<Q", self.VTABLE))
        # Source Start reads these short-string fields from retained config.
        for offset, value in ((0x18, b"graph.json"), (0x38, b"weights.params")):
            self.uc.mem_write(self.STATE + offset, value + b"\0")
            self.uc.mem_write(self.STATE + offset + 0x10, struct.pack("<QQ", len(value), 15))

        def stub(cpu, address, size, _):
            r = self.reg
            if address == self.base + 0x27c9:
                self.calls["create"] += 1
                cpu.reg_write(r.UC_X86_REG_RAX, self.MODEL)
            elif address == self.base + 0x27fe:
                assert cpu.reg_read(r.UC_X86_REG_RCX) == self.MODEL
                assert cpu.reg_read(r.UC_X86_REG_RDX) == self.STATE + 0x18
                assert cpu.reg_read(r.UC_X86_REG_R8) == self.STATE + 0x38
                self.calls["load"] += 1
                cpu.reg_write(r.UC_X86_REG_RAX, 0)
            elif address == self.base + 0x282e:
                assert cpu.reg_read(r.UC_X86_REG_RCX) == self.MODEL
                assert cpu.reg_read(r.UC_X86_REG_RDX) == 1
                self.calls["destroy"] += 1
                cpu.reg_write(r.UC_X86_REG_RAX, 0)
            else:
                raise AssertionError("Unexpected stub instruction")
            # Skip exactly the imported/virtual call; all surrounding source
            # instructions, pointer writes and conditional branches still run.
            cpu.reg_write(r.UC_X86_REG_RIP, address + size)

        for offset in (0x27c9, 0x27fe, 0x282e):
            self.uc.hook_add(UC_HOOK_CODE, stub, begin=self.base+offset, end=self.base+offset)

    def lifecycle(self, operation):
        begin, end = {"start": (0x27c0, 0x2808), "stop": (0x2810, 0x2843),
                      "release": (0x1040, 0x1042)}[operation]
        before = self.state()[0x90:]
        previous_pointer = struct.unpack("<Q", self.state()[0x10:0x18])[0]
        self.uc.reg_write(self.reg.UC_X86_REG_RSP, self.STACK + 0xff08)
        self.uc.reg_write(self.reg.UC_X86_REG_RCX, self.MODULE)
        self._run(begin, end)
        assert self.uc.reg_read(self.reg.UC_X86_REG_RAX) == 0
        assert self.state()[0x90:] == before, operation
        pointer = struct.unpack("<Q", self.state()[0x10:0x18])[0]
        expected_pointer = previous_pointer if operation == "release" else self.MODEL if operation == "start" else 0
        assert pointer == expected_pointer


def verify(dll):
    cases = []
    for version, processor_type in ((1, LipPostprocessorV1), (2, LipPostprocessor)):
        uninterrupted = LipOracle(dll, version=version)
        recovered = LifecycleOracle(dll, version=version)
        translated = processor_type()
        recovered.lifecycle("start")
        recovered.lifecycle("release")  # Source Release is also a no-op while active.
        rng = np.random.default_rng(20261114)
        breaks = {8, 26, 60, 100, 155, 220}
        outputs, states = hashlib.sha256(), hashlib.sha256()
        for number in range(240):
            if number in breaks:
                recovered.lifecycle("stop")
                recovered.lifecycle("stop")  # Already-stopped null branch.
                recovered.lifecycle("release")
                recovered.lifecycle("start")
                recovered.lifecycle("release")
            raw = rng.uniform(.05, .95, 30).astype(np.float32)
            raw[0] = 0 if 110 <= number < 130 else .9
            expected = np.asarray(uninterrupted.step(raw), dtype=np.float32).tobytes()
            actual = np.asarray(recovered.step(raw), dtype=np.float32).tobytes()
            assert actual == expected == translated.step(raw).tobytes(), (version, number)
            state = recovered.state()[0x90:]
            assert state == uninterrupted.state()[0x90:] == bytes(translated.memory)[0x90:]
            outputs.update(actual)
            states.update(state)
        recovered.lifecycle("stop")
        recovered.lifecycle("release")
        assert recovered.calls == {"create": 7, "load": 7, "destroy": 7}
        cases.append({"version": version, "frames": 240, "stop_start_cycles": len(breaks),
                      "model_stub_calls": recovered.calls,
                      "release_keeps_active_and_stopped_model_pointer": True,
                      "outputs_and_numerical_state_bit_exact": True,
                      "outputs_sha256": outputs.hexdigest(), "states_sha256": states.hexdigest()})
    return {"source_sha256": EXPECTED_SHA256,
            "method": "Original Start, Stop, Release and numerical instructions in Unicorn; model boundaries stubbed",
            "frames_compared": sum(case["frames"] for case in cases), "cases": cases,
            "hardware_accessed": False, "native_vendor_process_started": False,
            "limitations": ["Synthetic raw model outputs; no model execution in this comparison",
                            "Numerical state excludes pointer/configuration bytes below 0x90",
                            "Camera reconnect scheduling and physical recovery are not observed"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dll", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = verify(args.dll)
    with args.output.open("x") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")
    print(f"Compared {result['frames_compared']} frames through original predictor lifecycle")
