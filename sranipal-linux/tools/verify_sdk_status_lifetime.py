#!/usr/bin/env python3
"""Inspect original SDK status-handle lifetime through Initial and Release.

This oracle executes the original SDK entry points with a controlled module
service. It proves handle selection and requested lifecycle calls, not the
Windows service's final device state. No hardware or sockets are used.
"""
import argparse
import hashlib
import json
import struct
from pathlib import Path

EXPECTED = "58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e"
HANDLE_RVAS = {"legacy_lip": 0x16a04, "modern_eye": 0x16a08,
               "legacy_eye": 0x16a0c, "face_camera": 0x16a10,
               "eye_camera": 0x16a14, "facial_driver": 0x16a18,
               "modern_lip": 0x16a1c}
PREDICTION_TYPES = (12, 10, 14, 15)
PREDICTION_FIELDS = ("legacy_eye", "legacy_lip", "modern_eye", "modern_lip")


def verify(path):
    import pefile
    from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
    from unicorn.x86_const import (UC_X86_REG_RAX, UC_X86_REG_RCX,
                                   UC_X86_REG_RDX, UC_X86_REG_RSP,
                                   UC_X86_REG_RIP, UC_X86_REG_R8)

    blob = Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest() != EXPECTED:
        raise ValueError("Unexpected original SRanipal SDK")
    pe = pefile.PE(data=blob)
    base, stack = 0x180000000, 0x20000000
    end, output, stubs = stack+0x8000, stack+0x9000, stack+0xa000

    class Oracle:
        def __init__(self, *, identity=True):
            self.uc = uc = Uc(UC_ARCH_X86, UC_MODE_64)
            uc.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage+4095) & ~4095)
            uc.mem_write(base, pe.get_memory_mapped_image())
            uc.mem_map(stack, 0x10000)
            self.imports, self.kinds, self.states = {}, {}, {}
            self.calls, self.fail = [], None
            self.faults, self.occurrences = {}, {}
            self.identity, self.available = identity, True
            self.parameter_return = 0
            self.create_error_output = None
            self.next_id = 100
            for group in pe.DIRECTORY_ENTRY_IMPORT:
                if group.dll != b"ViveSR_Client.dll":
                    continue
                for imp in group.imports:
                    address = stubs+16*len(self.imports)
                    self.imports[address] = imp.name.decode()
                    uc.mem_write(imp.address, struct.pack("<Q", address))
            uc.hook_add(UC_HOOK_CODE, self.hook)

        def return_from_call(self, value=None):
            uc = self.uc
            sp = uc.reg_read(UC_X86_REG_RSP)
            address, = struct.unpack("<Q", uc.mem_read(sp, 8))
            if value is not None:
                uc.reg_write(UC_X86_REG_RAX, value & 0xffffffff)
            uc.reg_write(UC_X86_REG_RSP, sp+8)
            uc.reg_write(UC_X86_REG_RIP, address)

        def hook(self, uc, address, size, _):
            if address == end:
                uc.emu_stop()
                return
            # Temporary configuration container and security-cookie machinery.
            if address in (base+0x78d0, base+0x7990, base+0xc740):
                self.return_from_call()
                return
            # The selected headset is licensed and identifies as Vive Pro Eye.
            if address in (base+0x18c0, base+0x7230):
                self.return_from_call(int(self.identity) if address == base+0x7230 else 1)
                return
            if address not in self.imports:
                return
            name = self.imports[address]
            argument = uc.reg_read(UC_X86_REG_RCX) & 0xffffffff
            if argument >= 2**31:
                argument -= 2**32
            pointer = uc.reg_read(UC_X86_REG_RDX)
            third = uc.reg_read(UC_X86_REG_R8)
            self.calls.append((name, argument))
            occurrence = self.occurrences.get(name, 0) + 1
            self.occurrences[name] = occurrence
            result = 0
            if self.fail == name:
                result, self.fail = 1026, None
            elif (name, occurrence) in self.faults:
                result = self.faults.pop((name, occurrence))
            elif name == "ViveSR_CreateModule":
                if argument not in self.kinds:
                    self.kinds[argument] = self.next_id
                    self.states[self.next_id] = 0
                    self.next_id += 1
                uc.mem_write(pointer, struct.pack("<i", self.kinds[argument]))
            elif name in ("ViveSR_InitialModule", "ViveSR_ReleaseModule"):
                self.states[argument] = 1
            elif name == "ViveSR_StartModule":
                self.states[argument] = 2
            elif name == "ViveSR_StopModule":
                self.states[argument] = 3
            elif name == "ViveSR_DestroyModule":
                self.states.pop(argument, None)
                self.kinds = {kind: handle for kind, handle in self.kinds.items() if handle != argument}
            elif name == "ViveSR_GetParameterBool":
                uc.mem_write(third, bytes([int(self.available)]))
                result = self.parameter_return
            elif name == "ViveSR_GetModuleInfo":
                record = bytearray(20)
                struct.pack_into("<h", record, 4, self.states.get(argument, 0))
                uc.mem_write(pointer, bytes(record))
                result = 0 if argument in self.states else 1011
            elif name not in ("ViveSR_LinkModule", "ViveSR_GetContextInfo",
                              "ViveSR_CreateContext", "ViveSR_SetParameterBool"):
                raise AssertionError(f"Unexpected import {name}")
            if result and name == "ViveSR_CreateModule" and self.create_error_output is not None:
                # Client RVA 0x5090 copies reply+4 to its caller even when
                # reply status is nonzero. Exercise that SDK-visible write.
                uc.mem_write(pointer, struct.pack("<i", self.create_error_output))
            self.return_from_call(result)

        def call(self, method, selector):
            uc = self.uc
            self.calls.clear()
            self.occurrences.clear()
            uc.mem_write(stack, bytes([0xa5])*0x5000)
            sp = stack+0x4008
            uc.mem_write(sp, struct.pack("<Q", end))
            uc.mem_write(output, struct.pack("<i", 99))
            uc.reg_write(UC_X86_REG_RSP, sp)
            uc.reg_write(UC_X86_REG_RCX, selector)
            uc.reg_write(UC_X86_REG_RDX, output if method == "GetStatus" else 0)
            entry = {"Initial": 0x72a0, "Release": 0x7a50, "GetStatus": 0x7ba0}[method]
            uc.emu_start(base+entry, end, count=5000)
            if uc.reg_read(UC_X86_REG_RIP) != end:
                raise AssertionError("Original SDK entry point did not return")
            result = uc.reg_read(UC_X86_REG_RAX) & 0xffffffff
            if result >= 2**31:
                result -= 2**32
            return {"method": method, "selector": selector, "result": result,
                    "output": struct.unpack("<i", uc.mem_read(output, 4))[0]
                    if method == "GetStatus" else None,
                    "calls": list(self.calls), **self.snapshot()}

        def snapshot(self):
            uc = self.uc
            return {"stored_handles": {
                        name: struct.unpack("<i", uc.mem_read(base+rva, 4))[0]
                        for name, rva in HANDLE_RVAS.items()},
                    "initialized_flags": list(uc.mem_read(base+0x16a20, 5)),
                    "ready": bool(uc.mem_read(base+0x16a01, 1)[0])}

    orders = ((1, 3), (3, 1), (0, 2), (2, 0))
    lifecycle, failures, traces = [], [], []
    for order in orders:
        family = order[0] & 1
        for released in order:
            oracle = Oracle()
            setup = [oracle.call("Initial", selector) for selector in order]
            if any(row["result"] for row in setup):
                raise AssertionError("Controlled setup unexpectedly failed")
            expected_handle = oracle.kinds[10 if family else 11]
            before = oracle.call("GetStatus", family)
            release = oracle.call("Release", released)
            after = oracle.call("GetStatus", family)
            restart = oracle.call("Initial", released)
            resumed = oracle.call("GetStatus", family)
            if release["stored_handles"] != before["stored_handles"]:
                raise AssertionError("Release changed a status handle")
            for row in (before, after, resumed):
                if row["calls"] != [("ViveSR_GetModuleInfo", expected_handle)]:
                    raise AssertionError("GetStatus changed which module it queries")
            expected_stops = [oracle.kinds[9 if family else 11],
                              oracle.kinds[{0: 12, 1: 10, 2: 14, 3: 15}[released]]]
            if release["calls"] != [("ViveSR_StopModule", handle) for handle in expected_stops]:
                raise AssertionError("Unexpected Release lifecycle calls")
            if release["result"] != 0 or restart["result"] != 0:
                raise AssertionError("Controlled release/restart failed")
            lifecycle.append({"initial_order": order, "released": released,
                              "queried_handle_before_after_restart": expected_handle,
                              "requested_stop_handles": expected_stops,
                              "release_preserves_stored_handles": True,
                              "mock_public_status_before_after_restart":
                                  [row["output"] for row in (before, after, resumed)]})
            traces.append(setup+[before, release, after, restart, resumed])
        for failed_import in ("ViveSR_CreateModule", "ViveSR_InitialModule",
                              "ViveSR_StartModule", "ViveSR_LinkModule"):
            oracle = Oracle()
            first = oracle.call("Initial", order[0])
            prior_handle = oracle.kinds[10] if order[0] == 1 else None
            oracle.fail = failed_import
            failed = oracle.call("Initial", order[1])
            status = oracle.call("GetStatus", family)
            expected_handle = prior_handle if order == (1, 3) else -1
            if failed["result"] != 1026 or oracle.fail is not None:
                raise AssertionError("Injected initialization failure not exercised")
            if status["calls"] != [("ViveSR_GetModuleInfo", expected_handle)]:
                raise AssertionError("Unexpected status handle after initialization failure")
            failures.append({"initial_order": order, "failed_import": failed_import,
                             "initial_error": failed["result"],
                             "queried_handle_after_failure": expected_handle,
                             "mock_public_status": status["output"],
                             "mock_query_error": status["result"]})
            traces.append([first, failed, status])
    def camera_field(selector):
        return "face_camera" if selector & 1 else "eye_camera"

    def startup_calls(selector, camera, prediction, *, identity=True):
        calls = [("ViveSR_GetContextInfo", 0),
                 ("ViveSR_CreateModule", 9 if selector & 1 else 11)]
        if not selector & 1:
            calls += [("ViveSR_GetParameterBool", camera)]
        use_prediction = selector & 1 or identity
        if use_prediction:
            calls += [("ViveSR_CreateModule", PREDICTION_TYPES[selector])]
        for name in ("ViveSR_InitialModule", "ViveSR_StartModule"):
            calls += [(name, camera)]
            if use_prediction:
                calls += [(name, prediction)]
        if use_prediction:
            calls += [("ViveSR_LinkModule", camera)]
        return calls

    def stop_calls(camera, prediction, *, identity=True):
        return [("ViveSR_StopModule", camera)] + (
            [("ViveSR_StopModule", prediction)] if identity else [])

    def cleanup_calls(camera, prediction, faults=None):
        calls, occurrences = [], {}
        for module in (camera, prediction):
            for name in ("ViveSR_StopModule", "ViveSR_ReleaseModule", "ViveSR_DestroyModule"):
                calls.append((name, module))
                occurrences[name] = occurrences.get(name, 0)+1
                if (faults or {}).get((name, occurrences[name]), 0):
                    break
        return calls

    extended = []
    for selector in range(4):
        for prior_success in (False, True):
            oracle = Oracle()
            rows = [oracle.call("Initial", selector)] if prior_success else []
            fault_index = len(rows)
            fault_name = "ViveSR_LinkModule" if prior_success else "ViveSR_CreateModule"
            oracle.faults = {(fault_name, 1): 1026}
            rows += [oracle.call("Initial", selector), oracle.call("GetStatus", selector & 1)]
            assert rows[-1]["result"] == 1011 and rows[-1]["output"] == 0
            if prior_success:
                rows += [oracle.call("Release", selector ^ 1), oracle.call("GetStatus", selector & 1)]
                expected_status = (0, 1) if selector == 3 else (1011, 0)
                assert (rows[-1]["result"], rows[-1]["output"]) == expected_status
            rows += [oracle.call("Release", selector), oracle.call("GetStatus", selector & 1)]
            assert rows[-1]["result"] == -2 and rows[-1]["output"] == 99
            traces.append(rows)
            extended.append({"case": "failed-initial-readiness-is-observable", "selector": selector,
                             "prior_success": prior_success, "fault_trace_index": fault_index,
                             "failed_import": fault_name, "trace": rows})

        oracle = Oracle()
        first = oracle.call("Initial", selector)
        camera = first["stored_handles"][camera_field(selector)]
        prediction = first["stored_handles"][PREDICTION_FIELDS[selector]]
        repeat = oracle.call("Initial", selector)
        stop = oracle.call("Release", selector)
        stopped = oracle.call("GetStatus", selector & 1)
        restop = oracle.call("Release", selector)
        restart = oracle.call("Initial", selector)
        for row in (first, repeat, restart):
            assert row["result"] == 0 and row["calls"] == startup_calls(selector, camera, prediction)
            assert row["initialized_flags"] == [int(i == selector) for i in range(5)]
            assert row["ready"]
        for row in (stop, restop):
            assert row["result"] == 0 and row["calls"] == stop_calls(camera, prediction)
            assert row["stored_handles"] == first["stored_handles"]
            assert row["initialized_flags"] == [0]*5 and not row["ready"]
        assert stopped["result"] == -2 and stopped["output"] == 99 and not stopped["calls"]
        rows = [first, repeat, stop, stopped, restop, restart]
        traces.append(rows)
        extended.append({"case": "repeat-initial-release-restart", "selector": selector, "trace": rows})

        for failed_stop in (1, 2):
            oracle = Oracle()
            first = oracle.call("Initial", selector)
            other = oracle.call("Initial", selector ^ 2)
            oracle.faults = {("ViveSR_StopModule", failed_stop): 1026}
            released = oracle.call("Release", selector)
            assert released["calls"] == stop_calls(
                other["stored_handles"][camera_field(selector)], first["stored_handles"][PREDICTION_FIELDS[selector]])
            assert released["result"] == 0 and not oracle.faults
            assert released["stored_handles"] == other["stored_handles"]
            flags = other["initialized_flags"].copy()
            flags[selector] = 0
            assert released["initialized_flags"] == flags and released["ready"]
            rows = [first, other, released]
            traces.append(rows)
            extended.append({"case": "release-ignores-confirmed-stop-error", "selector": selector,
                             "failed_stop": failed_stop, "trace": rows})

        failure_sites = [(name, occurrence) for name in
                         ("ViveSR_CreateModule", "ViveSR_InitialModule", "ViveSR_StartModule")
                         for occurrence in (1, 2)] + [("ViveSR_LinkModule", 1)]
        for prior in (None, selector, selector ^ 2, selector ^ 1):
            for failed_import, occurrence in failure_sites:
                oracle = Oracle()
                rows = [] if prior is None else [oracle.call("Initial", prior)]
                before = oracle.snapshot()
                next_id = oracle.next_id
                camera_kind = 9 if selector & 1 else 11
                camera = oracle.kinds.get(camera_kind, next_id)
                if camera_kind not in oracle.kinds:
                    next_id += 1
                prediction = oracle.kinds.get(PREDICTION_TYPES[selector], next_id)
                if failed_import == "ViveSR_CreateModule":
                    prediction = before["stored_handles"][PREDICTION_FIELDS[selector]]
                    if occurrence == 1:
                        camera = before["stored_handles"][camera_field(selector)]
                expected = startup_calls(selector, camera, prediction)
                positions = [i for i, (name, _) in enumerate(expected) if name == failed_import]
                expected = expected[:positions[occurrence-1]+1] + cleanup_calls(camera, prediction)
                oracle.faults = {(failed_import, occurrence): 1026}
                failed = oracle.call("Initial", selector)
                assert not oracle.faults and failed["result"] == 1026
                assert failed["calls"] == expected, (selector, prior, failed_import, occurrence, failed["calls"], expected)
                handles = before["stored_handles"].copy()
                handles[camera_field(selector)] = handles[PREDICTION_FIELDS[selector]] = -1
                assert failed["stored_handles"] == handles
                # Initial never clears a prior success flag on error, even
                # when rollback has destroyed its stored module handles.
                assert failed["initialized_flags"] == before["initialized_flags"] and failed["ready"]
                rows += [failed]
                traces.append(rows)
                extended.append({"case": "initial-failure-rollback", "selector": selector,
                                 "prior_selector": prior, "failed_import": failed_import,
                                 "failed_occurrence": occurrence, "trace": rows})

        for cleanup_name in ("ViveSR_StopModule", "ViveSR_ReleaseModule", "ViveSR_DestroyModule"):
            for occurrence in (1, 2):
                oracle = Oracle()
                first = oracle.call("Initial", selector)
                camera, prediction = (first["stored_handles"][field]
                                      for field in (camera_field(selector), PREDICTION_FIELDS[selector]))
                cleanup_fault = {(cleanup_name, occurrence): 1036}
                oracle.faults = {("ViveSR_LinkModule", 1): 1026, **cleanup_fault}
                failed = oracle.call("Initial", selector)
                assert not oracle.faults and failed["result"] == 1026
                assert failed["calls"] == startup_calls(selector, camera, prediction)+cleanup_calls(camera, prediction, cleanup_fault)
                assert failed["initialized_flags"] == first["initialized_flags"] and failed["ready"]
                rows = [first, failed]
                traces.append(rows)
                extended.append({"case": "rollback-error-short-circuits-only-one-handle", "selector": selector,
                                 "cleanup_error_import": cleanup_name, "cleanup_error_occurrence": occurrence, "trace": rows})

        for occurrence in (1, 2):
            oracle = Oracle()
            oracle.faults = {("ViveSR_InitialModule", occurrence): 1021}
            initial = oracle.call("Initial", selector)
            assert initial["result"] == 0 and not oracle.faults
            assert initial["initialized_flags"][selector] == 1
            traces.append([initial])
            extended.append({"case": "accept-invalid-change-only-at-initial", "selector": selector,
                             "initial_occurrence": occurrence, "trace": [initial]})

        for occurrence in (1, 2):
            for reply_handle in (-1, 321):
                oracle = Oracle()
                first = oracle.call("Initial", selector)
                oracle.faults = {("ViveSR_CreateModule", occurrence): 1026}
                oracle.create_error_output = reply_handle
                camera = first["stored_handles"][camera_field(selector)]
                prediction = first["stored_handles"][PREDICTION_FIELDS[selector]]
                if occurrence == 1:
                    camera = reply_handle
                else:
                    prediction = reply_handle
                expected = startup_calls(selector, camera, prediction)
                position = [i for i, (name, _) in enumerate(expected) if name == "ViveSR_CreateModule"][occurrence-1]
                failed = oracle.call("Initial", selector)
                assert failed["result"] == 1026 and not oracle.faults
                assert failed["calls"] == expected[:position+1]+cleanup_calls(camera, prediction)
                traces.append([first, failed])
                extended.append({"case": "create-error-output-controls-rollback-handle", "selector": selector,
                                 "failed_occurrence": occurrence, "reply_handle": reply_handle,
                                 "trace": [first, failed]})

    for selector in (0, 2):
        oracle = Oracle(identity=False)
        initial = oracle.call("Initial", selector)
        camera = initial["stored_handles"]["eye_camera"]
        released = oracle.call("Release", selector)
        assert initial["result"] == 0 and initial["calls"] == startup_calls(selector, camera, None, identity=False)
        assert released["result"] == 0 and released["calls"] == stop_calls(camera, None, identity=False)
        traces.append([initial, released])
        extended.append({"case": "non-pro-eye-camera-only", "selector": selector, "trace": [initial, released]})
        for available in (False, True):
            for parameter_return in (0, 1026):
                oracle = Oracle()
                first = oracle.call("Initial", selector)
                oracle.available, oracle.parameter_return = available, parameter_return
                repeated = oracle.call("Initial", selector)
                assert repeated["result"] == (0 if available else 1038)
                assert repeated["initialized_flags"] == first["initialized_flags"]
                if not available:
                    camera = first["stored_handles"]["eye_camera"]
                    expected = [("ViveSR_GetContextInfo", 0), ("ViveSR_CreateModule", 11),
                                ("ViveSR_GetParameterBool", camera)] + cleanup_calls(camera, None)[:3]
                    assert repeated["calls"] == expected
                    assert repeated["stored_handles"]["eye_camera"] == -1
                    assert repeated["stored_handles"][PREDICTION_FIELDS[selector]] == first["stored_handles"][PREDICTION_FIELDS[selector]]
                rows = [first, repeated]
                traces.append(rows)
                extended.append({"case": "eye-availability-uses-byte-not-return-code", "selector": selector,
                                 "available": available, "query_error": parameter_return, "trace": rows})

    return {
        "sdk_sha256": EXPECTED,
        "method": "Unicorn executes complete original Initial, Release and GetStatus entry points.",
        "substitutions": [
            "Temporary configuration container constructors/destructors and security-cookie helper.",
            "License and Vive Pro Eye identity checks return true.",
            "ViveSR_Client imports use a deterministic in-memory service with module IDs starting "
            "at 100, stable IDs per module type until Destroy, and explicit synthetic states.",
            "Injected errors leave Create output untouched unless a create-error-output case "
            "explicitly supplies a reply handle. The latter models the client wrapper's "
            "unconditional reply+4 output copy at RVA 0x5141. GetParameterBool's equivalent "
            "byte copy is at RVA 0x5f66. No Windows service allocation-failure payload is inferred.",
        ],
        "successful_lifecycle_scenarios": lifecycle,
        "partial_initialization_failure_scenarios": failures,
        "base_lifecycle_traces": traces[:len(lifecycle)+len(failures)],
        "extended_lifecycle_scenarios": extended,
        "extended_scenario_count": len(extended),
        "scenario_count": len(traces),
        "sdk_entrypoint_calls": sum(map(len, traces)),
        "trace_sha256": hashlib.sha256(json.dumps(traces, sort_keys=True).encode()).hexdigest(),
        "all_handle_and_call_expectations_match": True,
        "limitations": [
            "The real Windows service, threads, device modules and owner maps are not executed.",
            "Reported mock public statuses depend on the injected service states; they are not "
            "observations of Windows runtime stop behavior.",
            "No claim about cold loader initialization, hardware behavior, multi-process state "
            "or simultaneous calls. Each scenario uses one SDK process with sequential calls.",
        ],
    }


def write_report(report, output):
    """Keep the review summary separate from complete reproducible traces."""
    summary = dict(report)
    fixture = {
        "sdk_sha256": summary["sdk_sha256"],
        "base_lifecycle_traces": summary.pop("base_lifecycle_traces"),
        "extended_lifecycle_scenarios": summary.pop("extended_lifecycle_scenarios"),
    }
    trace_path = output.with_name("sdk-status-lifetime-traces.json")
    payload = (json.dumps(fixture, indent=2)+"\n").encode()
    trace_path.write_bytes(payload)
    summary["trace_fixture"] = {
        "file": trace_path.name,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "base_scenarios": len(fixture["base_lifecycle_traces"]),
        "extended_scenarios": len(fixture["extended_lifecycle_scenarios"]),
    }
    output.write_text(json.dumps(summary, indent=2)+"\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = verify(args.dll)
    write_report(report, args.output)
    print(json.dumps({key: report[key] for key in ("scenario_count", "sdk_entrypoint_calls",
                                                  "all_handle_and_call_expectations_match")}, indent=2))
