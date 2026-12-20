#!/usr/bin/env python3
"""Compare Rust HTC HID codecs with bounded original instructions, offline.

Requires the authorized SRanipal asset directory, built Rust library, pefile and
Unicorn. No original DLL is loaded into a native process and no device API runs.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import sys
import zlib

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64
from unicorn.x86_const import (
    UC_X86_REG_RAX, UC_X86_REG_RBP, UC_X86_REG_RCX, UC_X86_REG_RDX,
    UC_X86_REG_RIP, UC_X86_REG_RSP, UC_X86_REG_R8, UC_X86_REG_R15,
)

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'src'))
from sranipal_linux.eye_hid import build_keepalive, challenge_crc
from sranipal_linux.rust_hid import library
from sranipal_linux.rust_library import default_library

EMULATION_TIMEOUT_US = 100_000
EMULATION_MAX_INSTRUCTIONS = 20_000


class BoundedUc:
    """Apply a wall timeout to existing helpers that already bound instructions."""
    def __init__(self, *args, **kwargs):
        self._machine = Uc(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._machine, name)

    def emu_start(self, begin, until, timeout=EMULATION_TIMEOUT_US,
                  count=EMULATION_MAX_INSTRUCTIONS):
        if not 0 < count <= EMULATION_MAX_INSTRUCTIONS:
            raise ValueError('Every emulation must have a finite instruction bound')
        if not 0 < timeout <= EMULATION_TIMEOUT_US:
            raise ValueError('Every emulation must have a finite wall timeout')
        return self._machine.emu_start(begin, until, timeout=timeout, count=count)


@contextmanager
def rust_selection():
    previous = os.environ.get('SRANIPAL_LINUX_WIRE')
    os.environ['SRANIPAL_LINUX_WIRE'] = 'rust'
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop('SRANIPAL_LINUX_WIRE', None)
        else:
            os.environ['SRANIPAL_LINUX_WIRE'] = previous


def load_helper(name):
    spec = importlib.util.spec_from_file_location(name, REPO / 'tools' / f'{name}.py')
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    # The initial-request helper imports Uc locally and already supplies both
    # bounds. The other two helpers use this module-level Uc binding.
    if hasattr(helper, 'Uc'):
        helper.Uc = BoundedUc
    return helper


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verify(assets):
    assets = Path(assets).resolve()
    native_path = default_library()
    native_digest = digest(native_path)
    library()  # Check and load the actual Rust codec symbols before comparison.
    reference = load_helper('verify_eye_hid_source')
    tracking = load_helper('verify_tracking_status_report')
    sender = load_helper('verify_status_send_semantics')
    dll = assets / 'eye_camera_device/vive_pro_eye/libEChipConnection.dll'
    root = assets / 'USBDevConnectDLL.dll'
    device = assets / 'eye_camera_device/vive_pro_eye/USBDevConnectDLL.dll'
    with rust_selection():
        result = {
            'created_at_utc': datetime.now(timezone.utc).isoformat(),
            'selection': {'SRANIPAL_LINUX_WIRE': 'rust'},
            'rust_library_path': str(native_path),
            'rust_library_sha256': native_digest,
            'libechip_source': reference.verify(dll),
            'initial_request': reference.verify_status_request_assembly(dll),
            'prediction_report': tracking.verify(root, device),
            'prediction_send': sender.verify([root, device]),
            'original_instructions_emulated': True,
            'hardware_accessed': False,
            'native_vendor_process_started': False,
        }
    blob = dll.read_bytes()
    if hashlib.sha256(blob).hexdigest() != reference.EXPECTED_SHA256:
        raise ValueError('Original HID DLL identity changed')
    pe = pefile.PE(data=blob)
    base = pe.OPTIONAL_HEADER.ImageBase
    machine = BoundedUc(UC_ARCH_X86, UC_MODE_64)
    machine.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    machine.mem_write(base, pe.get_memory_mapped_image())
    stack, buffer = 0x20000000, 0x30000000
    machine.mem_map(stack, 0x20000)
    machine.mem_map(buffer, 0x10000)

    def execute(start, end):
        machine.emu_start(base + start, base + end)
        if machine.reg_read(UC_X86_REG_RIP) != base + end:
            raise AssertionError('Original instruction block did not finish within its bounds')

    def original_crc(data, seed):
        machine.mem_write(buffer, data)
        machine.reg_write(UC_X86_REG_RCX, seed)
        machine.reg_write(UC_X86_REG_RDX, buffer)
        machine.reg_write(UC_X86_REG_R8, len(data))
        execute(0x14f0, 0x1534)
        return machine.reg_read(UC_X86_REG_RAX) & 0xffffffff

    rng = random.Random(0x2978)
    cases = packing_cases = nonce_cases = 0
    lengths = [1, 2, 3, 63, 64, 65, 255, 256, 1023, 1024]
    lengths += [rng.randrange(1, 1025) for _ in range(502)]
    for length in lengths:
        serial = bytes(rng.randrange(1, 256) for _ in range(length))
        nonce = rng.randbytes(2)
        serial_crc = original_crc(serial, 0)
        crc = original_crc(nonce, serial_crc)
        if serial_crc != zlib.crc32(serial) or crc != zlib.crc32(nonce, serial_crc):
            raise AssertionError('Original CRC disagrees with standard incremental IEEE CRC-32')
        if crc != challenge_crc(serial, nonce, backend='rust'):
            raise AssertionError('Rust challenge CRC disagrees with the original helper')
        report = b'\x03\xd0\x2c' + bytes(58) + bytes([rng.randrange(256)]) + nonce
        bp = stack + 0x9000
        machine.reg_write(UC_X86_REG_RBP, bp)
        machine.mem_write(bp - 0xb4, report)
        execute(0x943c, 0x9450)
        if bytes(machine.mem_read(bp + 0x158, 2)) != nonce:
            raise AssertionError('Original nonce extraction differs from report bytes 62 and 63')
        nonce_cases += 1
        expected = build_keepalive(serial, report, backend='rust')
        for canary in (0x5a, 0xa5):
            sp = stack + 0x8000
            machine.mem_write(sp, bytes([canary]) * 0x300)
            machine.reg_write(UC_X86_REG_RSP, sp)
            machine.reg_write(UC_X86_REG_RBP, sp + 0x100)
            machine.reg_write(UC_X86_REG_R15, crc)
            execute(0x96c4, 0x9711)
            if bytes(machine.mem_read(sp + 0x50, 56)) != expected[4:60]:
                raise AssertionError('Rust keepalive payload disagrees with original assembly')
            packing_cases += 1
        cases += 1
    result['original_crc_and_keepalive_payload'] = {
        'dll_sha256': reference.EXPECTED_SHA256,
        'method': 'Original CRC/nonce/payload instruction emulation compared directly with Rust codecs',
        'crc_helper_range_va': ['0x1800014f0', '0x180001534'],
        'crc_end_is_before_ret': True,
        'crc_cases': cases,
        'crc_invocations': cases * 2,
        'nonce_copy_range_va': ['0x18000943c', '0x180009450'],
        'nonce_copy_cases': nonce_cases,
        'payload_range_va': ['0x1800096c4', '0x180009711'],
        'payload_cases': packing_cases,
        'payload_matches_linux_report_offsets_inclusive': [4, 59],
        'stack_canaries': [90, 165],
        'entry_context': 'RBP=RSP+0x100 from prologue 0x180008960; R15D=computed CRC',
        'full_request_send_or_header_factory_executed': False,
        'source_ranges_sha256': {
            f'{start:#x}:{end:#x}': hashlib.sha256(pe.get_data(start, end-start)).hexdigest()
            for start, end in [(0x14f0, 0x1534), (0x943c, 0x9450), (0x96c4, 0x9711)]
        },
    }
    result['emulation_limits'] = {
        'maximum_instructions_per_invocation': EMULATION_MAX_INSTRUCTIONS,
        'timeout_microseconds_per_invocation': EMULATION_TIMEOUT_US,
        'initial_request_instruction_bound': 1000,
        'prediction_report_instruction_bound': 1000,
        'prediction_send_instruction_bound': 100,
    }
    snapshot = REPO / 'evidence/usb-status-analysis-20261110.snapshot.json'
    result['rea_evidence_reused'] = {
        'snapshot': str(snapshot.relative_to(REPO)),
        'snapshot_sha256': digest(snapshot) if snapshot.is_file() else None,
        'SetEyeStatus': 'ev_6da2ed7a231d1311d056ee23562d805b75a47351b1e3cc360461bec5519e94aa',
        'enumeration_helper': 'ev_3a9b45d8f4c126ae7b02e9d63f6d599c127fd3519e1f25b0ade287fa4928105f',
        'static_only': True,
    }
    result['verification_source_sha256'] = {
        str(path.relative_to(REPO)): digest(path)
        for path in [Path(__file__).resolve()] + [REPO/'tools'/f'{name}.py' for name in
            ('verify_eye_hid_source', 'verify_tracking_status_report', 'verify_status_send_semantics')]
    }
    result['limitations'] = [
        'Encoding comparisons do not establish the original Windows scheduling policy or the Linux 500ms rate limit.',
        'Device serial conversion/selection, cold-start acceptance and firmware response are not established.',
        'Initial request bytes 13..59 are unspecified in the original stack; Linux deliberately zeros them. Full-packet identity is not claimed.',
        'Keepalive verification executes the CRC helper, nonce copy and 56-byte payload assembly, not enumeration or the header/send path.',
        'Predictor send semantics cover a bounded block with r15=0; full enumeration and later cleanup are not emulated.',
        'These are offline Rust codec checks, not native hidraw transport or headset tests.',
    ]
    if digest(native_path) != native_digest:
        raise RuntimeError('Rust library changed during verification; discard this run')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assets', type=Path, required=True,
                        help='Authorized extracted SourceDir/SRanipal directory')
    parser.add_argument('--output', type=Path, required=True, help='New evidence JSON path')
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(args.output)
    result = verify(args.assets)
    with args.output.open('x') as output:
        json.dump(result, output, indent=2)
        output.write('\n')
    print(json.dumps({
        'output': str(args.output.resolve()), 'rust_library_sha256': result['rust_library_sha256'],
        'original_crc_cases': result['original_crc_and_keepalive_payload']['crc_cases'],
        'keepalive_payload_cases': result['original_crc_and_keepalive_payload']['payload_cases'],
        'prediction_report_cases': result['prediction_report']['cases'],
        'initial_request_cases': len(result['initial_request']['runs']),
        'hardware_accessed': False,
    }))


if __name__ == '__main__':
    main()
