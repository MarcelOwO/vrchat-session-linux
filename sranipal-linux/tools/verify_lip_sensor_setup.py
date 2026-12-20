"""Compare Windows camera lifecycle calls and sensor register reports with the Linux sender."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
from unittest.mock import Mock, patch
import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
from unicorn.x86_const import (UC_X86_REG_RAX, UC_X86_REG_RCX, UC_X86_REG_RDX,
                               UC_X86_REG_R8, UC_X86_REG_RIP, UC_X86_REG_RSP)
from sranipal_linux.lip_discovery import FacialCameraCandidate
from sranipal_linux.lip_uvc import _configure_facial_sensor, FacialStreamControl, FacialSensorControlError
from sranipal_linux.lip_property_call import property_header

SHA256 = '9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77'


def reference(pe, size, *, release=False):
    base = pe.OPTIONAL_HEADER.ImageBase
    vm = Uc(UC_ARCH_X86, UC_MODE_64)
    vm.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    vm.mem_write(base, pe.get_memory_mapped_image())
    heap, stack, stubs = 0x20000000, 0x30000000, 0x40000000
    for address in (heap, stack, stubs):
        vm.mem_map(address, 0x10000)
    vm.mem_write(base + 0xc814, struct.pack('<I', 1))
    vm.mem_write(base + 0xc820, struct.pack('<H', size - 16))
    vm.mem_write(base + 0xc824, struct.pack('<I', size))
    vm.mem_write(base + 0x81f0, struct.pack('<Q', stubs))
    vm.mem_write(base + 0x81e8, struct.pack('<Q', stubs+8))
    frames = []
    next_alloc = heap
    vectors = {}

    def helper(cpu, address, insn_size, user):
        nonlocal next_alloc
        arg = cpu.reg_read(UC_X86_REG_RCX)
        data = cpu.reg_read(UC_X86_REG_RDX)
        n = cpu.reg_read(UC_X86_REG_R8)
        if address == stubs:
            cpu.reg_write(UC_X86_REG_RAX, next_alloc)
            next_alloc += (arg + 15) & ~15
        elif address == base + 0x60e0:
            if arg not in vectors:
                vectors[arg] = (next_alloc, 0)
                next_alloc += 128
            start, count = vectors[arg]
            cpu.mem_write(start + 4*count, bytes(cpu.mem_read(data, 4)))
            vectors[arg] = start, count+1
            cpu.mem_write(arg, struct.pack('<3Q', start, start + 4*(count+1), start + 128))
        elif address == base + 0x7828:
            cpu.mem_write(arg, bytes([data & 255]) * n)
        elif address == base + 0x79a6:
            cpu.mem_write(arg, bytes(cpu.mem_read(data, n)))
        elif address == base + 0x4b80:
            frames.append(bytes(cpu.mem_read(arg, size)))
            cpu.reg_write(UC_X86_REG_RAX, 0)
        sp = cpu.reg_read(UC_X86_REG_RSP)
        cpu.reg_write(UC_X86_REG_RIP, struct.unpack('<Q', cpu.mem_read(sp, 8))[0])
        cpu.reg_write(UC_X86_REG_RSP, sp+8)

    for address in (stubs, stubs+8, base+0x60e0, base+0x7828, base+0x79a6, base+0x4b80):
        vm.hook_add(UC_HOOK_CODE, helper, begin=address, end=address)
    vm.reg_write(UC_X86_REG_RSP, stack+0x8000)
    start, end, count = (0x53b0, 0x543a, 1) if release else (0x5470, 0x576d, 11)
    vm.emu_start(base+start, base+end, count=20000)
    if vm.reg_read(UC_X86_REG_RIP) != base+end or len(frames) != count:
        raise AssertionError(f'Windows sensor routine {start:#x} did not produce {count} reports')
    return frames


def reference_stream_switch(pe, stage, size, write_status, read_status, markers):
    """Run a lifecycle entry and its exchange, replacing only the device/OS edges."""
    entries = {'start': 0x3060, 'stop': 0x3250, 'release': 0x2f00}
    base = pe.OPTIONAL_HEADER.ImageBase
    vm = Uc(UC_ARCH_X86, UC_MODE_64)
    vm.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    vm.mem_write(base, pe.get_memory_mapped_image())
    heap, stack, stubs = 0x20000000, 0x30000000, 0x40000000
    for address in (heap, stack, stubs):
        vm.mem_map(address, 0x10000)
    owner, logger, vtable, camera = (heap + offset for offset in (0, 0x80, 0x100, 0x200))
    def pointer(location, value):
        vm.mem_write(location, struct.pack('<Q', value))
    pointer(owner + 8, logger)
    pointer(owner + 16, camera)
    pointer(logger, vtable)
    pointer(vtable + 0x48, stubs + 0x30)
    for slot, offset in ((0x81f0, 0), (0x81e8, 0x10), (0x8068, 0x20)):
        pointer(base + slot, stubs + offset)
    vm.mem_write(base + 0xc814, struct.pack('<I', 1))
    vm.mem_write(base + 0xc824, struct.pack('<I', size))
    reports = []
    reads = 0
    next_alloc = heap + 0x1000

    def helper(cpu, address, insn_size, user):
        nonlocal reads, next_alloc
        arg = cpu.reg_read(UC_X86_REG_RCX)
        data = cpu.reg_read(UC_X86_REG_RDX)
        count = cpu.reg_read(UC_X86_REG_R8)
        if address == stubs:
            if arg != size:
                raise AssertionError('Unexpected stream exchange allocation length')
            cpu.reg_write(UC_X86_REG_RAX, next_alloc)
            next_alloc += size
        elif address == base + 0x7828:
            cpu.mem_write(arg, bytes([data & 255]) * count)
        elif address == base + 0x79a6:
            cpu.mem_write(arg, bytes(cpu.mem_read(data, count)))
        elif address == base + 0x49c0:
            reports.append(bytes(cpu.mem_read(arg, size)))
            cpu.reg_write(UC_X86_REG_RAX, write_status)
        elif address == base + 0x4aa0:
            marker = markers[min(reads, len(markers)-1)]
            cpu.mem_write(arg, bytes([marker]) + bytes([0xa5]) * (size-1))
            cpu.reg_write(UC_X86_REG_RAX, read_status)
            reads += 1
        elif address == base + 0x5d70:
            cpu.reg_write(UC_X86_REG_RAX, 1)  # Device already identified.
        sp = cpu.reg_read(UC_X86_REG_RSP)
        cpu.reg_write(UC_X86_REG_RIP, struct.unpack('<Q', cpu.mem_read(sp, 8))[0])
        cpu.reg_write(UC_X86_REG_RSP, sp+8)

    # Release's video-close and sensor register sequence have separate checks.
    for address in (stubs, stubs+0x10, stubs+0x20, stubs+0x30, base+0x7828, base+0x79a6,
                    base+0x49c0, base+0x4aa0, base+0x5d70, base+0x3d90, base+0x1240, base+0x53b0):
        vm.hook_add(UC_HOOK_CODE, helper, begin=address, end=address)
    stop = stubs + 0x100
    sp = stack + 0x8008
    pointer(sp, stop)
    vm.reg_write(UC_X86_REG_RSP, sp)
    vm.reg_write(UC_X86_REG_RCX, owner)
    vm.emu_start(base + entries[stage], stop, count=100000)
    if vm.reg_read(UC_X86_REG_RIP) != stop:
        raise AssertionError(f'Windows {stage} did not return')
    return reports, reads, vm.reg_read(UC_X86_REG_RAX) & 0xffffffff


def verify_stream_switches(pe):
    scenarios = {
        # write HRESULT, read HRESULT, marker sequence (last repeats), expected writes and reads.
        'complete': (0, 0, [0x56], 1, 1),
        'delayed_marker': (0, 0, [0, 0x50, 0x56], 1, 3),
        'marker_absent': (0, 0, [0], 1, 12),
        'read_error': (0, 0x80004005, [0x56], 1, 144),
        'write_error': (0x80004005, 0, [0x56], 12, 1),
    }
    results = {}
    cases = 0
    linux_policy = {}
    linux_cases = 0
    candidate = FacialCameraCandidate('/dev/mock', '0bb4:0321', 'HTC Multimedia Camera', 0, '/sys/mock')
    for size in (64, 384):
        switch_hashes = {}
        for stage in ('start', 'stop', 'release'):
            expected = bytes((0x50, 0x14, 0, int(stage == 'start'))) + bytes(size-4)
            for name, (write_status, read_status, markers, writes, reads) in scenarios.items():
                sent, actual_reads, result = reference_stream_switch(pe, stage, size, write_status, read_status, markers)
                if sent != [expected]*writes or actual_reads != reads or result != 0:
                    raise AssertionError(f'Windows stream switch mismatch for {stage}/{size}/{name}')
                cases += 1
                # Stop and Release share the same Linux switch. Only transport
                # errors intentionally differ from the Windows lifecycle result.
                if stage == 'release':
                    continue
                sent_linux = []
                reads_linux = 0
                def operation(header, report):
                    nonlocal reads_linux
                    if header == property_header('set', 0):
                        sent_linux.append(report)
                        return (write_status if write_status < 2**31 else write_status - 2**32), report
                    if header != property_header('get', 0):
                        raise AssertionError('Unexpected UVC request')
                    marker = markers[min(reads_linux, len(markers)-1)]
                    reads_linux += 1
                    return (read_status if read_status < 2**31 else read_status - 2**32), bytes([marker])+bytes(size-1)
                io = Mock(side_effect=operation)
                io.negotiate.return_value = size
                with patch('sranipal_linux.lip_uvc._candidate_operation', return_value=io), patch('sranipal_linux.lip_uvc.time.sleep'):
                    control = FacialStreamControl(candidate, 0)
                    try:
                        control.set_enabled(stage == 'start', wait_for_reply=True)
                    except FacialSensorControlError:
                        policy = 'transport_error'
                    else:
                        policy = 'continued'
                if sent_linux != sent or reads_linux != actual_reads:
                    raise AssertionError(f'Linux stream report or read count differs for {stage}/{size}/{name}')
                if (policy == 'transport_error') != bool(write_status or read_status):
                    raise AssertionError(f'Unexpected Linux stream policy for {stage}/{size}/{name}')
                linux_policy[name] = policy
                linux_cases += 1
            switch_hashes[stage] = hashlib.sha256(expected).hexdigest()
        results[size] = switch_hashes
    return {'input_report_sha256': results, 'cases': cases,
            'start_prefix_hex': '50140001', 'stop_and_release_prefix_hex': '50140000',
            'remaining_report_bytes': 'zero',
            'property_helper_calls': {name: {'set': values[3], 'get': values[4]} for name, values in scenarios.items()},
            'lifecycle_return_in_all_cases': 0, 'linux_comparisons': linux_cases,
            'linux_result_by_case': linux_policy,
            'scope': 'Complete Windows Start, Stop and Release entry points on the identified-device path; original stream exchange/retry loop. Transport helpers, allocator, memory helpers, sleep, logging and Release camera/sensor calls stubbed. No hardware I/O.'}


def verify(path):
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != SHA256:
        raise ValueError('Unexpected camera DLL')
    pe = pefile.PE(data=blob)
    # Match actual direct calls at both ends of each lifecycle stage.
    sites = {
        'identify_for_setup': (0x2c17,0x5d70), 'initialize_sensor': (0x2c20,0x5470),
        'packing_query': (0x2c8c,0x4c80), 'open_camera': (0x2cef,0x13a0),
        'start_stream_exchange': (0x322c,0x4b80), 'stop_stream_exchange': (0x3361,0x4b80),
        'release_camera': (0x2f2a,0x1240), 'release_sensor': (0x2f38,0x53b0),
        'release_stream_exchange': (0x2f8a,0x4b80),
    }
    for name,(at,target) in sites.items():
        if pe.get_data(at,5) != bytes([0xe8]) + struct.pack('<i',target-at-5):
            raise AssertionError(f'Unexpected {name} call at RVA {at:#x}')
    hashes = {}
    release_hashes = {}
    for size in (64,384):
        expected = reference(pe, size)
        observed = []
        def operation(header, report):
            if header == property_header('set',0):
                observed.append(report)
                return 0, report
            return 0, b'\x56' + bytes(size-1)
        _configure_facial_sensor(operation, size)
        if observed != expected:
            raise AssertionError(f'Sensor report mismatch for {size}-byte property')
        hashes[size] = hashlib.sha256(b''.join(observed)).hexdigest()
        observed.clear()
        candidate = FacialCameraCandidate('/dev/mock', '0bb4:0321', 'HTC Multimedia Camera', 0, '/sys/mock')
        mock_io = Mock(side_effect=operation)
        mock_io.negotiate.return_value = size
        with patch('sranipal_linux.lip_uvc._candidate_operation', return_value=mock_io):
            FacialStreamControl(candidate, 0).release_sensor()
        if observed != reference(pe, size, release=True):
            raise AssertionError(f'Release report mismatch for {size}-byte property')
        release_hashes[size] = hashlib.sha256(observed[0]).hexdigest()
    return {'camera_sha256': SHA256, 'report_series_sha256': hashes, 'reports_per_series': 11,
            'release_report_sha256': release_hashes, 'release_reports_per_series': 1,
            'stream_switch': verify_stream_switches(pe),
            'source_rvas': {name:hex(at) for name,(at,target) in sites.items()},
            'scope': 'Original setup and release register reports at the property exchange boundary. Allocator, memory helpers, vector append and property transport mocked. Hardware unverified.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll', type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.dll), indent=2))
