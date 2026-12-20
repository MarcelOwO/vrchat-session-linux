#!/usr/bin/env python3
"""Replay the 1.3.1.1 runtime's module listener and eye-settings monitor offline."""
import argparse
import json
from pathlib import Path
import struct

from unicorn import Uc, UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_64
from unicorn.x86_const import (
    UC_X86_REG_EBX, UC_X86_REG_ECX, UC_X86_REG_EDX, UC_X86_REG_ESI,
    UC_X86_REG_R8, UC_X86_REG_RAX, UC_X86_REG_RBP, UC_X86_REG_RCX,
    UC_X86_REG_RDI, UC_X86_REG_RDX, UC_X86_REG_RIP, UC_X86_REG_RSP,
)
from verify_dashboard_agreement import RUNTIME, import_call, load_pe


API = '65f260a4aa80bdfbaec1748405d3376376825afa90c1e4d960760e89af30c819'
DRIVER = '57438fc018461e795c2770794e5b9c4f130d1cc373283237c7603f0397fae88f'
RUNTIME_BASE, DRIVER_BASE = 0x140000000, 0x180000000
SCRATCH, SELECTOR, STOP, TICKS, SLEEP, ENABLE = (0x30000000 + i * 0x100 for i in range(6))


def branch(pe, rva, opcode):
    code = pe.get_data(rva, len(opcode) + 4)
    assert code.startswith(opcode)
    return rva + len(code) + struct.unpack_from('<i', code, len(opcode))[0]


def import_name(pe, rva):
    address = pe.OPTIONAL_HEADER.ImageBase + rva
    return next((lib.dll.decode(), sym.name.decode()) for lib in pe.DIRECTORY_ENTRY_IMPORT
                for sym in lib.imports if sym.address == address)


def thunk(pe, rva, expected):
    target = branch(pe, rva, b'\xff\x25')
    assert import_name(pe, target)[1] == expected
    return target


def verify(root):
    api = load_pe(root/'ViveSR_API.dll', API)
    runtime = load_pe(root/'sr_runtime.exe', RUNTIME)
    kinds = {}
    for kind, expected in ((11, 'EyeCameraModule'), (12, 'EyePredictionModule'), (14, 'EyePredictionModule_v2')):
        address, = struct.unpack('<Q', api.get_data(0x15670 + 8 * kind, 8))
        name = api.get_string_at_rva(address - api.OPTIONAL_HEADER.ImageBase).decode('ascii')
        assert name == expected
        kinds[kind] = name
    driver = load_pe(root/'eye_camera_device/vive_pro_eye/EyeDeviceConfiguration.dll', DRIVER)
    assert runtime.OPTIONAL_HEADER.ImageBase == RUNTIME_BASE and driver.OPTIONAL_HEADER.ImageBase == DRIVER_BASE
    assert struct.unpack('<ii', runtime.get_data(0x43078, 8)) == (-1, -1)
    assert branch(runtime, 0x16416, b'\x48\x8d\x15') == 0xf0f0
    thunk(runtime, branch(runtime, 0x1641f, b'\xe8'), 'ViveSR_Runtime_ListenCreateModule')
    table = struct.unpack('<7I', runtime.get_data(0xf1a8, 28))
    assert table[11 - 9:13 - 9] == (0xf129, 0xf135)
    assert branch(runtime, 0xd641, b'\x48\x8d\x15') == 0x43078
    assert runtime.get_data(0xd648, 5) == bytes.fromhex('b9 0b000000')
    thunk(runtime, branch(runtime, 0xd64d, b'\xe8'), 'ViveSR_CreateModule')
    thunk(runtime, branch(runtime, 0xd663, b'\xe8'), 'ViveSR_InitialModule')
    assert runtime.get_data(0x28888, 36) == 'EnableEyeTracking\0'.encode('utf-16le')
    assert runtime.get_data(0x28948, 22) == 'UserConfig\0'.encode('utf-16le')
    assert runtime.get_data(0x28848, 8) == b'APPDATA\0'
    assert runtime.get_data(0x21c5, 3) == bytes.fromhex('83 c8 ff')
    import_call(runtime, 0x22d4, 'GetPrivateProfileIntW')
    assert branch(runtime, 0xc63d, b'\x48\x8d\x05') == 0x2af48
    assert runtime.get_data(0x2af48, 20) == b'PeriodicPowerSignal\0'
    import_call(runtime, 0xc6a9, 'LoadLibraryW')
    import_call(runtime, 0xc6c8, 'GetProcAddress')
    assert runtime.get_data(0xc6ce, 14) == bytes.fromhex('488944fb30 48ffc7 4883ff05 7ce4')
    assert runtime.get_data(0x10623, 4) == bytes.fromhex('488b5050')
    assert next(s.address for s in driver.DIRECTORY_ENTRY_EXPORT.symbols if s.name == b'PeriodicPowerSignal') == 0x6ed0
    import_call(driver, 0x6ef7, 'EnableEyeFeature')
    assert import_name(driver, 0x244a8) == ('libEChipConnection.dll', 'EnableEyeFeature')
    stops_at = [thunk(runtime, branch(runtime, address, b'\xe8'), 'ViveSR_StopModule')
                for address in (0x10641, 0x1064e)]
    assert len(set(stops_at)) == 1
    import_call(runtime, 0x106c5, '_Xtime_get_ticks')
    import_call(runtime, 0x1070c, '_Thrd_sleep')

    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    for pe in (runtime, driver):
        base = pe.OPTIONAL_HEADER.ImageBase
        image = pe.get_memory_mapped_image()
        uc.mem_map(base, (len(image) + 4095) & ~4095)
        uc.mem_write(base, image)
    uc.mem_map(SCRATCH, 0x20000)
    entry_sp = SCRATCH + 0x1c000

    def ptr(address, value):
        uc.mem_write(address, struct.pack('<Q', value))

    def setting(raw):
        # Skip path construction; use the actual selector 0 and conversion/return
        # block with a simulated GetPrivateProfileIntW result.
        uc.reg_write(UC_X86_REG_ESI, 0)
        uc.reg_write(UC_X86_REG_RDI, 0)
        uc.reg_write(UC_X86_REG_RBP, entry_sp - 0x2000)
        uc.reg_write(UC_X86_REG_RSP, entry_sp)
        uc.mem_write(SCRATCH + 0x1700, struct.pack('<I', raw & 0xffffffff))
        uc.emu_start(RUNTIME_BASE + 0x2273, RUNTIME_BASE + 0x22e2, count=50)
        assert uc.reg_read(UC_X86_REG_RIP) == RUNTIME_BASE + 0x22e2
        return uc.reg_read(UC_X86_REG_EBX)

    assert import_name(runtime, 0x272c8)[1] == 'GetPrivateProfileIntW'
    for slot, mock in [(0x272c8, SELECTOR), (stops_at[0], STOP), (0x27460, TICKS), (0x27468, SLEEP)]:
        ptr(RUNTIME_BASE + slot, mock)
    ptr(DRIVER_BASE + 0x244a8, ENABLE)
    ptr(RUNTIME_BASE + 0x43fd8, SCRATCH + 0x1000)
    fake_return = SCRATCH + 0x900
    current = {}
    ticks = 10_000_000
    stop_after = 1
    iterations = 0
    actions = []

    def ret(value=0):
        pos = uc.reg_read(UC_X86_REG_RSP)
        target, = struct.unpack('<Q', uc.mem_read(pos, 8))
        uc.reg_write(UC_X86_REG_RAX, value)
        uc.reg_write(UC_X86_REG_RSP, pos + 8)
        uc.reg_write(UC_X86_REG_RIP, target)

    def intercept(machine, address, size, context):
        nonlocal iterations
        if address == SELECTOR:
            assert machine.reg_read(UC_X86_REG_RCX) == RUNTIME_BASE + 0x28948
            assert machine.reg_read(UC_X86_REG_RDX) == RUNTIME_BASE + 0x28888
            assert machine.reg_read(UC_X86_REG_R8) == 2
            ret(struct.unpack('<I', machine.mem_read(SCRATCH + 0x1700, 4))[0])
        elif address == RUNTIME_BASE + 0x2180:
            assert machine.reg_read(UC_X86_REG_ECX) == 0
            ret(current['settings'][iterations])
        elif address == RUNTIME_BASE + 0xf030:  # caller only consumes the equipment predicate's boolean
            ret(1)
        elif address == STOP:
            target = machine.reg_read(UC_X86_REG_ECX)
            actions.append(['StopModule', target if target < 2**31 else target - 2**32,
                            machine.reg_read(UC_X86_REG_EDX)])
            ret(0)
        elif address == ENABLE:
            actions.append(['EnableEyeFeature', machine.reg_read(UC_X86_REG_ECX), machine.reg_read(UC_X86_REG_EDX)])
            ret(0)
        elif address == TICKS:
            ret(ticks)
        elif address == SLEEP:
            seconds, nanos = struct.unpack('<qi', machine.mem_read(machine.reg_read(UC_X86_REG_RCX), 12))
            assert (seconds, nanos) == (3, 0)  # start time 1 s plus 2 s
            iterations += 1
            actions.append(['sleep_delay_ms', 2000])
            if iterations == stop_after:
                machine.mem_write(RUNTIME_BASE + 0x43042, b'\0')
            ret(0)
        elif address == RUNTIME_BASE + 0x224d0:  # security cookie
            ret(0)

    uc.hook_add(UC_HOOK_CODE, intercept)
    creation = []
    def handles():
        return list(struct.unpack('<ii', uc.mem_read(RUNTIME_BASE + 0x43078, 8)))

    for kind, module, status, expected in [(11, 99, 1, [-1,-1]), (12,-1,0,[-1,-1]), (11,37,0,[37,-1]),
                                           (12,58,0,[37,58]), (13,90,0,[37,58]), (14,61,0,[37,58]),
                                           (12,60,0,[37,60])]:
        uc.reg_write(UC_X86_REG_RSP, entry_sp)
        ptr(entry_sp, fake_return)
        uc.reg_write(UC_X86_REG_RCX, kind)
        uc.reg_write(UC_X86_REG_RDX, module & 0xffffffff)
        uc.reg_write(UC_X86_REG_R8, status)
        uc.emu_start(RUNTIME_BASE + 0xf0f0, fake_return, count=100)
        assert uc.reg_read(UC_X86_REG_RIP) == fake_return and handles() == expected
        creation.append({'kind': kind, 'module': module, 'status': status, 'registered': handles()})

    outputs = []
    for raw, callback, registered in [([0], True, [-1,-1]), ([0,0,1,1,0], True, [37,60]),
                                       ([1], False, [37,60]), ([2,3,-1], True, [37,60])]:
        uc.mem_write(RUNTIME_BASE + 0x43078, struct.pack('<ii', *registered))
        current['settings'] = [setting(value) for value in raw]
        assert current['settings'] == [0 if value == 2 else value & 0xffffffff for value in raw]
        uc.mem_write(RUNTIME_BASE + 0x43040, bytes([0,0,1,0]))
        ptr(SCRATCH + 0x1050, DRIVER_BASE + 0x6ed0 if callback else 0)
        uc.reg_write(UC_X86_REG_RSP, entry_sp)
        ptr(entry_sp, fake_return)
        iterations, stop_after = 0, len(raw)
        actions.clear()
        uc.emu_start(RUNTIME_BASE + 0x105b0, fake_return, count=2000)
        assert uc.reg_read(UC_X86_REG_RIP) == fake_return and iterations == stop_after
        expected = []
        for value in current['settings']:
            if value == 0:
                expected += [['StopModule', module, 0] for module in registered]
            elif callback:
                expected += [['EnableEyeFeature', 1, 1]]
            expected += [['sleep_delay_ms', 2000]]
        assert actions == expected
        outputs.append({'profile_dwords': raw, 'callback_resolved': callback, 'handles': registered,
                        'observed_calls': list(actions)})
    return {'reference_sha256': {'sr_runtime.exe': RUNTIME, 'EyeDeviceConfiguration.dll': DRIVER, 'ViveSR_API.dll': API},
            'rea_runtime_imports': 'ev_d800beedc73d5111f88d8cca5dc9dae6c856dd7b4597f48e3e1818ad51748e63',
            'method': 'Original x64 creation listener, profile integer comparison, complete settings loop and optional linked power export under Unicorn. Win32/CRT/profile and module/driver API boundaries are fixtures. No hardware or device command issued.',
            'capture': {'callback_registration_rva': '0x1641f', 'post_create_listener_rva': '0xf0f0',
                        'api_module_names': kinds, 'api_module_name_table_rva': '0x15670',
                        'image_initialized_handles': [-1,-1], 'kind_to_handle': {'11':'0x43078','12':'0x4307c'},
                        'direct_create_and_initial_kind_11_rva': '0xd641', 'create_listener_trials': creation},
            'setting': {'selector': 0, 'section':'UserConfig','key':'EnableEyeTracking','win32_default':2,
                        'disabled_values':[0,2], 'enabled_values':'Every other DWORD.',
                        'no_APPDATA':'getenv NULL returns -1 at 0x21c5 and monitor treats it as enabled.'},
            'monitor_trials':outputs,
            'dynamic_link': {'constructor_rva':'0xc5f0', 'resolver_loop_rva':'0xc6c0',
                             'resolved_slot':'EyeDeviceConfiguration.dll!PeriodicPowerSignal at object+0x50',
                             'device_boundary':'PeriodicPowerSignal RVA 0x6ed0 calls libEChipConnection.dll!EnableEyeFeature(1,1) at 0x6ef7'},
            'related_owner_semantics':'See runtime-global-module-lifecycle.json, stop_0x3290: PID-zero stop of a running module stops the worker while preserving registered owner keys.',
            'scope': 'Stops only the two recorded global handles, PID 0, each disabled iteration. An enabled iteration optionally calls PeriodicPowerSignal; no StartModule call in this monitor. Do not infer a restart of SDK clients, HID packet frequency, or stops of kind 14 (v2 prediction), facial modules, or independent streaming owners.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, help='Extracted SourceDir/SRanipal directory')
    print(json.dumps(verify(parser.parse_args().root), indent=2))
