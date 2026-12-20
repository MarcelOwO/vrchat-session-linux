#!/usr/bin/env python3
"""Bounded original camera exchange replay, including mutable helper buffers.

``reference_exchange(dll, request, writes, reads)`` accepts helper scripts of
``(signed_hresult, full_updated_buffer)`` pairs. It executes only the pinned
outer exchange, mocking its two lower helpers, memory helpers, allocation and
Sleep. Input transcripts and ordered wait events expose mutation/reset order.
No Windows process, USB endpoint, or physical device is opened.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import struct
from typing import Sequence

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
from unicorn.x86_const import (
    UC_X86_REG_RAX, UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8, UC_X86_REG_R9,
    UC_X86_REG_RSP, UC_X86_REG_RIP,
)


EXPECTED_SHA256 = "9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77"
SOURCE_RANGE = "0x180004b80..0x180004c76"
MAX_INSTRUCTIONS = 50_000
TIMEOUT_US = 1_000_000
Script = Sequence[tuple[int, bytes]]


@dataclass(frozen=True)
class ReferenceExchange:
    status: int
    buffer: bytes
    write_status: int
    write_calls: int
    read_calls: int
    last_marker: int
    wait_count: int
    write_inputs: tuple[bytes, ...]
    read_inputs: tuple[bytes, ...]
    events: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class ReferencePropertyCall:
    status: int
    buffer: bytes
    attempts: int
    inputs: tuple[bytes, ...]
    events: tuple[tuple[str, int], ...]


def _checked_script(script: Script, size: int, limit: int) -> tuple[tuple[int, bytes], ...]:
    result = tuple(script)
    if not 1 <= len(result) <= limit:
        raise ValueError(f"Script must contain 1..{limit} responses")
    for status, data in result:
        if type(status) is not int or not -(1 << 31) <= status < (1 << 31):
            raise ValueError("HRESULT must be a signed 32-bit integer")
        if not isinstance(data, bytes) or len(data) != size:
            raise ValueError("Script responses must be full-size immutable bytes")
    return result


def reference_exchange(path: str | Path, request: bytes, writes: Script,
                       reads: Script) -> ReferenceExchange:
    """Return original outer-exchange behavior at mocked lower-helper boundaries.

    A script exhaustion, unexpected control flow, timeout, or instruction-limit
    stop raises rather than manufacturing a result. Reports are bounded to the
    same 2..65536 byte domain as the pure Python exchange.
    """
    if not isinstance(request, bytes) or not 2 <= len(request) <= 65536:
        raise ValueError("Request must contain 2..65536 immutable bytes")
    n = len(request)
    writes = _checked_script(writes, n, 12)
    reads = _checked_script(reads, n, 144)
    blob = Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest() != EXPECTED_SHA256:
        raise ValueError("Unexpected facial camera DLL")
    pe = pefile.PE(data=blob)
    base = pe.OPTIONAL_HEADER.ImageBase
    if base != 0x180000000:
        raise AssertionError("Unexpected pinned-image base")
    vm = Uc(UC_ARCH_X86, UC_MODE_64)
    vm.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    vm.mem_write(base, pe.get_memory_mapped_image())
    stack, heap, stubs = 0x20000000, 0x30000000, 0x40000000
    vm.mem_map(stack, 0x10000)
    vm.mem_map(heap, 0x40000)
    vm.mem_map(stubs, 0x1000)
    request_ptr, incoming_ptr = heap + 0x10000, heap + 0x20000
    malloc, free, sleep, returned = (stubs + offset for offset in (0, 0x100, 0x200, 0x300))
    for slot, address in ((0x81f0, malloc), (0x81e8, free), (0x8068, sleep)):
        vm.mem_write(base + slot, struct.pack("<Q", address))
    vm.mem_write(base + 0xc824, struct.pack("<I", n))
    vm.mem_write(request_ptr, request)
    vm.mem_write(stack + 0x8000, struct.pack("<Q", returned))
    vm.reg_write(UC_X86_REG_RSP, stack + 0x8000)
    vm.reg_write(UC_X86_REG_RCX, request_ptr)
    write_inputs: list[bytes] = []
    read_inputs: list[bytes] = []
    events: list[tuple[str, int]] = []
    helpers = {base + 0x49c0, base + 0x4aa0, base + 0x7828, base + 0x79a6,
               malloc, free, sleep}

    def hook(cpu, address, _size, _user):
        if address == returned:
            cpu.emu_stop()
            return
        if address not in helpers:
            if not base + 0x4b80 <= address <= base + 0x4c76:
                raise AssertionError(f"Unexpected instruction address: {address:#x}")
            return
        rcx = cpu.reg_read(UC_X86_REG_RCX)
        rdx = cpu.reg_read(UC_X86_REG_RDX)
        r8 = cpu.reg_read(UC_X86_REG_R8)
        if address in (base + 0x49c0, base + 0x4aa0):
            is_write = address == base + 0x49c0
            inputs, script = (write_inputs, writes) if is_write else (read_inputs, reads)
            expected_ptr = request_ptr if is_write else incoming_ptr
            if rcx != expected_ptr:
                raise AssertionError("Unexpected helper buffer pointer")
            index = len(inputs)
            if index >= len(script):
                raise AssertionError("Script exhausted before original exchange returned")
            inputs.append(bytes(cpu.mem_read(rcx, n)))
            status, data = script[index]
            events.append(("write" if is_write else "read", status))
            cpu.mem_write(rcx, data)
            cpu.reg_write(UC_X86_REG_RAX, status & 0xffffffff)
        elif address == base + 0x7828:
            if (rcx, rdx, r8) != (incoming_ptr, 0, n):
                raise AssertionError("Unexpected memset")
            cpu.mem_write(rcx, bytes(n))
        elif address == base + 0x79a6:
            if (rcx, rdx, r8) != (request_ptr, incoming_ptr + 1, n - 1):
                raise AssertionError("Unexpected shifted reply copy")
            cpu.mem_write(rcx, bytes(cpu.mem_read(rdx, r8)))
        elif address == malloc:
            if rcx != n:
                raise AssertionError("Unexpected allocation size")
            # Poison reused memory so zero-on-each-outer behavior is observable.
            cpu.mem_write(incoming_ptr, bytes([0xa5]) * n)
            cpu.reg_write(UC_X86_REG_RAX, incoming_ptr)
        elif address == free:
            if rcx != incoming_ptr:
                raise AssertionError("Unexpected free pointer")
        else:
            if rcx != 1:
                raise AssertionError("Unexpected sleep interval")
            events.append(("wait_ms", 1))
        sp = cpu.reg_read(UC_X86_REG_RSP)
        cpu.reg_write(UC_X86_REG_RIP, struct.unpack("<Q", cpu.mem_read(sp, 8))[0])
        cpu.reg_write(UC_X86_REG_RSP, sp + 8)

    vm.hook_add(UC_HOOK_CODE, hook)
    vm.emu_start(base + 0x4b80, returned, timeout=TIMEOUT_US, count=MAX_INSTRUCTIONS)
    if vm.reg_read(UC_X86_REG_RIP) != returned:
        raise AssertionError("Original exchange exceeded instruction/time bound")
    status = vm.reg_read(UC_X86_REG_RAX) & 0xffffffff
    if status >= 1 << 31:
        status -= 1 << 32
    return ReferenceExchange(
        status, bytes(vm.mem_read(request_ptr, n)), writes[len(write_inputs) - 1][0],
        len(write_inputs), len(read_inputs), reads[len(read_inputs) - 1][1][0],
        sum(event[0] == "wait_ms" for event in events),
        tuple(write_inputs), tuple(read_inputs), tuple(events),
    )


def reference_property_call(path: str | Path, direction: str, node: int,
                            buffer: bytes, script: Script) -> ReferencePropertyCall:
    """Replay either original lower retry helper with a mutable COM-call script."""
    if direction not in ("get", "set") or type(node) is not int or not 0 <= node <= 0xffffffff:
        raise ValueError("Expected get/set and uint32 topology node")
    if not isinstance(buffer, bytes) or not 1 <= len(buffer) <= 65536:
        raise ValueError("Expected 1..65536 immutable report bytes")
    n = len(buffer)
    script = _checked_script(script, n, 12)
    blob = Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest() != EXPECTED_SHA256:
        raise ValueError("Unexpected facial camera DLL")
    pe = pefile.PE(data=blob)
    base = pe.OPTIONAL_HEADER.ImageBase
    if base != 0x180000000:
        raise AssertionError("Unexpected pinned-image base")
    vm = Uc(UC_ARCH_X86, UC_MODE_64)
    vm.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    vm.mem_write(base, pe.get_memory_mapped_image())
    stack, heap, stubs = 0x20000000, 0x30000000, 0x40000000
    vm.mem_map(stack, 0x10000)
    vm.mem_map(heap, 0x30000)
    vm.mem_map(stubs, 0x1000)
    buffer_ptr = heap + 0x10000
    call, sleep, returned = stubs, stubs + 0x100, stubs + 0x200
    vm.mem_write(base + 0xc818, struct.pack("<Q", heap))
    vm.mem_write(base + 0xc810, struct.pack("<I", node))
    vm.mem_write(base + 0xc824, struct.pack("<I", n))
    vm.mem_write(heap, struct.pack("<Q", heap + 0x100))
    vm.mem_write(heap + 0x118, struct.pack("<Q", call))
    vm.mem_write(base + 0x8068, struct.pack("<Q", sleep))
    vm.mem_write(buffer_ptr, buffer)
    vm.mem_write(stack + 0x8000, struct.pack("<Q", returned))
    vm.reg_write(UC_X86_REG_RSP, stack + 0x8000)
    vm.reg_write(UC_X86_REG_RCX, buffer_ptr)
    start, end = (0x49c0, 0x4a9d) if direction == "set" else (0x4aa0, 0x4b7d)
    expected_header = bytes.fromhex("da0bcb2c3163db4f850e79054dbd5671") + struct.pack(
        "<III", 2, 0x10000002 if direction == "set" else 0x10000001, node)
    inputs, events = [], []

    def hook(cpu, address, _size, _user):
        if address == returned:
            cpu.emu_stop()
            return
        if address not in (call, sleep):
            if not base + start <= address <= base + end:
                raise AssertionError(f"Unexpected lower instruction: {address:#x}")
            return
        sp = cpu.reg_read(UC_X86_REG_RSP)
        if address == call:
            header = cpu.reg_read(UC_X86_REG_RDX)
            if bytes(cpu.mem_read(header, 28)) != expected_header:
                raise AssertionError("Property descriptor differs; final four bytes excluded")
            if cpu.reg_read(UC_X86_REG_R8) != 32 or cpu.reg_read(UC_X86_REG_R9) != buffer_ptr:
                raise AssertionError("Unexpected property ABI arguments")
            if struct.unpack("<I", cpu.mem_read(sp + 0x28, 4))[0] != n:
                raise AssertionError("Unexpected property ABI report length")
            index = len(inputs)
            if index >= len(script):
                raise AssertionError("COM script exhausted before helper returned")
            inputs.append(bytes(cpu.mem_read(buffer_ptr, n)))
            status, data = script[index]
            events.append(("call", status))
            cpu.mem_write(buffer_ptr, data)
            cpu.reg_write(UC_X86_REG_RAX, status & 0xffffffff)
        else:
            if cpu.reg_read(UC_X86_REG_RCX) != 1:
                raise AssertionError("Unexpected lower sleep interval")
            events.append(("wait_ms", 1))
        cpu.reg_write(UC_X86_REG_RIP, struct.unpack("<Q", cpu.mem_read(sp, 8))[0])
        cpu.reg_write(UC_X86_REG_RSP, sp + 8)

    vm.hook_add(UC_HOOK_CODE, hook)
    vm.emu_start(base + start, returned, timeout=TIMEOUT_US, count=MAX_INSTRUCTIONS)
    if vm.reg_read(UC_X86_REG_RIP) != returned:
        raise AssertionError("Original lower helper exceeded instruction/time bound")
    status = vm.reg_read(UC_X86_REG_RAX) & 0xffffffff
    if status >= 1 << 31:
        status -= 1 << 32
    return ReferencePropertyCall(status, bytes(vm.mem_read(buffer_ptr, n)), len(inputs),
                                 tuple(inputs), tuple(events))


def replay_scenarios(size: int):
    """Deterministic boundary scripts, including negative and positive HRESULTs."""
    request = bytes((index * 19 + 7) % 256 for index in range(size))

    def response(index, marker=0x56):
        return bytes([marker]) + bytes((index * 37 + j * 13) % 256 for j in range(size - 1))

    def case(name, write_statuses, read_statuses, markers):
        writes = [(status, response(i, 0x50 + i)) for i, status in enumerate(write_statuses)]
        reads = [(status, response(i + 20, marker))
                 for i, (status, marker) in enumerate(zip(read_statuses, markers, strict=True))]
        return name, request, writes, reads

    yield case("complete", [0], [0], [0x56])
    yield case("write_mutation_before_success", [-2147467259, 1, 0], [0], [0x56])
    yield case("write_exhaustion_still_reads", [-2147467259] * 12, [0], [0x56])
    yield case("missing_marker_stops_after_inner_limit", [0], [0] * 12, [0x55] * 12)
    yield case("delayed_marker_carries_read_mutation", [0], [0] * 12, [0x55] * 11 + [0x56])
    yield case("read_error_with_marker_keeps_retrying", [0], [-2147467259, 0], [0x56] * 2)
    yield case("outer_retry_resets_read_buffer", [0], [-2147467259] * 12 + [0], [0x56] * 13)
    yield case("last_inner_success_without_marker_stops_outer", [0], [-2147467259] * 11 + [0], [0x55] * 12)
    yield case("both_retry_budgets_exhausted", [1] * 12, [-2147467259] * 144, [0x56] * 144)
    yield case("positive_hresult_is_not_success", [0], [1] * 12 + [0], [0x56] * 13)


def verify(path: str | Path) -> dict:
    from sranipal_linux.lip_camera_exchange import camera_property_exchange
    from sranipal_linux.lip_property_call import call_property_with_retry

    cases = []
    for size in (2, 18, 64, 384):
        for name, request, writes, reads in replay_scenarios(size):
            original = reference_exchange(path, request, writes, reads)
            write_inputs, read_inputs, events = [], [], []

            def write(data):
                index = len(write_inputs)
                write_inputs.append(data)
                status, output = writes[index]
                events.append(("write", status))
                return status, output

            def read(data):
                index = len(read_inputs)
                read_inputs.append(data)
                status, output = reads[index]
                events.append(("read", status))
                return status, output

            def wait(seconds):
                if seconds != .001:
                    raise AssertionError("Unexpected model sleep")
                events.append(("wait_ms", 1))

            result = camera_property_exchange(request, write, read, wait)
            model = ReferenceExchange(
                result.status, result.buffer, result.write_status, result.write_calls,
                result.read_calls, result.last_marker,
                sum(event[0] == "wait_ms" for event in events),
                tuple(write_inputs), tuple(read_inputs), tuple(events),
            )
            if original != model:
                raise AssertionError(f"Original/model mismatch: {name}, size={size}")
            if original.write_inputs != (request,) + tuple(data for _, data in writes[:original.write_calls - 1]):
                raise AssertionError("SET did not retain preceding mutation")
            for i, data in enumerate(original.read_inputs):
                expected = bytes(size) if i % 12 == 0 else reads[i - 1][1]
                if data != expected:
                    raise AssertionError("GET mutation/reset order differs")
            if original.buffer[-1] != writes[original.write_calls - 1][1][-1]:
                raise AssertionError("Shifted reply did not preserve final SET byte")
            cases.append({
                "name": name, "report_bytes": size, "status": original.status,
                "write_status": original.write_status, "write_calls": original.write_calls,
                "read_calls": original.read_calls, "wait_count": original.wait_count,
                "last_marker": original.last_marker,
                "final_report_sha256": hashlib.sha256(original.buffer).hexdigest(),
            })
    lower_cases = 0
    for direction in ("get", "set"):
        for node in (0, 3, 0xffffffff):
            for size in (1, 18, 64, 384):
                for statuses in ([0], [-2147467259, 1, 0], [-2147467259] * 12):
                    request = bytes([0x89]) * size
                    script = [(status, bytes([i + 1]) * size) for i, status in enumerate(statuses)]
                    original = reference_property_call(path, direction, node, request, script)
                    inputs, events = [], []

                    def operation(_header, data):
                        index = len(inputs)
                        inputs.append(data)
                        status, output = script[index]
                        events.append(("call", status))
                        return status, output

                    def lower_wait(seconds):
                        if seconds != .001:
                            raise AssertionError("Unexpected lower model sleep")
                        events.append(("wait_ms", 1))

                    result = call_property_with_retry(direction, node, request, operation, lower_wait)
                    model = ReferencePropertyCall(result.status, result.buffer, result.attempts,
                                                  tuple(inputs), tuple(events))
                    if original != model:
                        raise AssertionError("Original lower helper mutation/order mismatch")
                    if original.inputs != (request,) + tuple(data for _, data in script[:-1]):
                        raise AssertionError("Lower retry did not retain prior mutation")
                    lower_cases += 1
    return {
        "camera_sha256": EXPECTED_SHA256, "source_range": SOURCE_RANGE,
        "cases": cases, "passed_cases": len(cases),
        "lower_helper_passed_cases": lower_cases,
        "lower_helper_ranges": ["0x1800049c0..0x180004a9d", "0x180004aa0..0x180004b7d"],
        "bounds_per_case": {"instructions": MAX_INSTRUCTIONS, "timeout_us": TIMEOUT_US},
        "verified": [
            "Signed HRESULT: exact zero only is success",
            "SET mutations carry across retries, including final trailing byte",
            "GET starts zeroed each outer retry; mutations carry across inner retries",
            "Reply shifts left one byte, preserving request's last byte",
            "Missing marker with final successful GET stops after 12 inner calls",
            "Nonzero read status with marker does not stop retrying",
            "Reads proceed after 12 failed SET helpers",
            "Ordered helper/status/1-ms wait events agree, not only totals",
            "Both lower COM helpers retain mutated input; exact-zero HRESULT gate and 12-attempt cap",
            "Lower COM GUID, property ID, flags, uint32 topology node, descriptor and report lengths",
        ],
        "limitations": [
            "Lower COM retry helpers are mocked at their entry boundaries",
            "Lower-helper cases separately execute retry instructions with COM method mocked",
            "Uninitialized final four bytes of the Windows property header are excluded",
            "Allocator, memcpy, memset and Sleep are modeled; allocation failure is excluded",
            "No OS property service, Linux USB ioctl, firmware or physical device is exercised",
            "Input domain permits 2..65536 bytes; audited fixture lengths are 2,18,64,384",
        ],
        "hardware_accessed": False,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dll", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = verify(args.dll)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({key: value for key, value in result.items() if key != "cases"}, indent=2))
