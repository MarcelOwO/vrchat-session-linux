#!/usr/bin/env python3
"""Verify the Windows 1.3.1.1 dashboard, companion scene and legacy eye-init gate offline."""
import argparse
import configparser
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_64, Uc
from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_EBX, UC_X86_REG_ECX,
                               UC_X86_REG_RIP, UC_X86_REG_RSP)

from verify_calibration_scene import read_objects


DASHBOARD = "4810891b46ee12e6d73240f7b6dedbd5182a8af0a93e67ae4d160b0d90540d33"
DASHBOARD_SCENE = "66cae5fe175fb242a04026a632a496cbe253f5093f0bec17ab027c95d6c3033d"
AGREEMENT = "0ea28a09e3dc0ccd59d6538c980f063b30d2fd659f2f63d022d5c22398ada03f"
AGREEMENT_SCENE = "5f21cd78e54d525cb798dbd889f7a0e172de8ecf6b3829ed0934064dd2fce7c6"
SDK = "58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e"
RUNTIME = "8bc01779e22cb21552365d288e682e271cda5e8c1cfb890d29fad4a9ba917095"


def load_pe(path, digest):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Unexpected reference file {path}")
    return pefile.PE(data=data)


def method(pe, rva):
    header = pe.get_data(rva, 12)
    if header[0] & 3 == 2:
        return pe.get_data(rva + 1, header[0] >> 2)
    assert header[0] & 3 == 3
    header_bytes = (struct.unpack_from("<H", header)[0] >> 12) * 4
    return pe.get_data(rva + header_bytes, struct.unpack_from("<I", header, 4)[0])


def expect(code, offset, hex_bytes):
    expected = bytes.fromhex(hex_bytes)
    assert code[offset:offset + len(expected)] == expected, (hex(offset), hex_bytes)


def inspect_dashboard(pe, objects):
    start = method(pe, 0x24c7)
    expect(start, 0x0b, "2d04 1f0a 2b02 1f3c")  # visible 60 fps, hidden 10
    expect(method(pe, 0x24fd), 0, "02 280d000006 02 2812000006 2a")
    expect(method(pe, 0x250c), 0x20, "06172e03162b0117")  # setting == 1
    click = method(pe, 0x2564)
    expect(click, 0x24, "2828000006 2d11")  # read AcceptEULA; nonzero enables
    expect(click, 0x36, "2810000006 2a")     # launch then return without a write
    for offset in (0x56, 0x8c):
        expect(click, offset, "282a000006")   # write enabled or disabled
    launch = method(pe, 0x2618)
    expect(launch, 5, "285500000a 8e 2d53")  # skip if companion process exists
    expect(launch, 0x32, "285a00000a 2c27")  # skip if companion file is absent
    expect(launch, 0x5a, "6f5f00000a 26 2a")
    assert b"EnableToggleClickHandler" in objects[405][1]
    assert [objects[i][1][-1] for i in (85, 94, 68, 59)] == [1, 1, 0, 1]
    return {"poll_at_update": ["EnableEyeTracking", "last calibration time"],
            "fps_at_start": {"visible": 60, "hidden": 10},
            "enable_without_acceptance": "start EyeEULA.exe -batchmode when absent; return",
            "disable": "write EnableEyeTracking=0", "ui_handler_rva": "0x2564"}


def inspect_agreement(pe, objects):
    # Resolve the target component for every serialized button/toggle callback.
    for component, event, target in [(103, "SetCalibrateButtonActive", 94),
                                      (110, "LaterButtonHandler", 94),
                                      (128, "CalibrateButtonHandler", 94),
                                      (137, "OpenLinkInBrowser", 95)]:
        body = objects[component][1]
        offset = body.index(event.encode("ascii"))
        assert struct.unpack_from("<iqI", body, offset - 16) == (0, target, len(event))
    fields = objects[94][1]
    assert [struct.unpack_from("<iq", fields, n) for n in (32, 44, 56, 68, 80)] == [
        (0, 138), (0, 0), (0, 24), (0, 25), (0, 103)]
    assert objects[103][1][-4:] == bytes(4)
    assert [objects[i][1][-1] for i in (19, 24, 25)] == [1, 0, 1]
    keys = []
    for component, suffix, enabled in [(138, "prompt", 0), (85, "background", 1)]:
        body = objects[component][1]
        key = f"vive.pro.eye.eula.{suffix}"
        assert body[12] == enabled and body[36:36 + len(key)] == key.encode("ascii")
        keys.append(key)
    expect(method(pe, 0x2624), 0x34, "282c000006 17 3310")  # already accepted == 1
    expect(method(pe, 0x2624), 0x46, "16 281500000a 2a")  # quit(0)
    expect(method(pe, 0x2680), 0, "281600000a 1b 336e")   # frameCount == 5
    expect(method(pe, 0x2680), 0x70, "17 6f1d00000a 2a") # enable prompt
    expect(method(pe, 0x6418), 0x87, "6f5e01000a 2c0a 20d5070000 281500000a")
    expect(method(pe, 0x66a0), 0x19, "6f6c01000a")  # DestroyOverlay on disable
    expect(method(pe, 0x3964), 5, "18 2f1b")  # external URL opens at most twice per process
    for rva, target in [(0x2728, 0x6b), (0x27ac, 0x7a)]:
        code = method(pe, rva)
        for field_offset, field_token, write_offset in [(8, 0x15, 0x18), (0x32, 0x14, 0x42),
                                                       (0x4f, 0x16, 0x5f)]:
            assert code[field_offset:field_offset+5] == struct.pack("<BI", 0x7b, 0x04000000 + field_token)
            expect(code, field_offset + 5, "7277000070")  # '1'
            expect(code, write_offset, "282d000006")      # WriteIniValueString
        expect(code, 0x23, "6f2000000a 2c")
        assert 0x2a + code[0x29] == target
        expect(code, target - 7, "16 281500000a 2a")
        expect(code, target, "200a040000 281500000a 2a")  # 1034
        if rva == 0x27ac:
            expect(code, 0x64, "282100000a 727b000070 6f2200000a")  # ShowDashboard(key)
    return {"ordinary_overlay_keys": keys, "prompt_enabled_on_frame": 5, "initially_checked": False,
            "learn_more_target": "Localization.OpenLinkInBrowser", "browser_open_limit": 2,
            "unchecked_later": {"writes": ["ReadEULA"], "exit": 1034},
            "checked_later": {"writes": ["ReadEULA", "EnableEyeTracking", "AcceptEULA"], "exit": 0},
            "checked_calibrate": "same three writes, show calibration dashboard, exit 0",
            "overlay_creation_failure_exit": 2005}


def replay_sdk_gate(pe, before, after, enabled):
    # Run the legacy Initial(0) branch from the verified SDK image. Only its config
    # getter and child launcher are replaced. The latter changes the mock INI.
    base = pe.OPTIONAL_HEADER.ImageBase
    machine = Uc(UC_ARCH_X86, UC_MODE_64)
    machine.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    machine.mem_write(base, pe.get_memory_mapped_image())
    machine.mem_map(0x20000000, 0x1000)
    machine.reg_write(UC_X86_REG_RSP, 0x20000800)
    launched = []
    selectors = []
    result = []

    def hook(uc, address, _size, _context):
        rva = address - base
        if rva in (0x7895, 0x7356):
            result.append("continue initialization" if rva == 0x7356 else uc.reg_read(UC_X86_REG_EBX))
            uc.emu_stop()
        elif rva in (0x18c0, 0x9480):
            if rva == 0x9480:
                launched.append(True)
                # Initial ignores this return value and re-reads the config.
                uc.reg_write(UC_X86_REG_EAX, 0xdeadbeef)
            else:
                selector = uc.reg_read(UC_X86_REG_ECX)
                selectors.append(selector)
                uc.reg_write(UC_X86_REG_EAX, {0: enabled, 2: after if launched else before}[selector])
            sp = uc.reg_read(UC_X86_REG_RSP)
            uc.reg_write(UC_X86_REG_RIP, int.from_bytes(uc.mem_read(sp, 8), "little"))
            uc.reg_write(UC_X86_REG_RSP, sp + 8)
    machine.hook_add(UC_HOOK_CODE, hook)
    machine.emu_start(base + 0x730c, base + 0x7896, count=100)
    assert len(result) == 1
    return {"accepted_initially": before, "accepted_after_prompt": after, "enabled": enabled,
            "invoked_companion": bool(launched), "setting_reads": selectors, "outcome": result[0]}


def import_call(pe, rva, expected):
    code = pe.get_data(rva, 6)
    assert code[:2] == b"\xff\x15"
    slot = pe.OPTIONAL_HEADER.ImageBase + rva + 6 + struct.unpack_from("<i", code, 2)[0]
    assert any(symbol.address == slot and symbol.name == expected.encode("ascii")
               for library in pe.DIRECTORY_ENTRY_IMPORT for symbol in library.imports)


def verify(root):
    config = root / "SRanipalConfig.ini"
    config_bytes = config.read_bytes()
    template_digest = hashlib.sha256(config_bytes).hexdigest()
    assert template_digest == "04a2c9f5bbb1a6a2d8afccac5be2e3d306f72a6b3725b8e162406d5fa82560de"
    ini = configparser.ConfigParser()
    ini.read_string(config_bytes.decode("utf-8-sig"))
    defaults = {flag: ini.getint("UserConfig", flag) for flag in ("ReadEULA", "AcceptEULA", "EnableEyeTracking")}
    assert list(defaults.values()) == [0, 0, 0]
    tools = root / "tools"
    dash = tools / "eye_calibration_dashboard/EyeCalibrationDashboard_Data"
    agreement = tools / "eye_eula/EyeEULA_Data"
    sdk = load_pe(dash / "Plugins/SRanipal.dll", SDK)
    runtime = load_pe(root / "sr_runtime.exe", RUNTIME)
    for rva, name in ((0x9673, "ShellExecuteExW"), (0x9680, "WaitForSingleObject"),
                      (0x968f, "GetExitCodeProcess")):
        import_call(sdk, rva, name)
    expect(sdk.get_data(0x9679, 7), 0, "83caff 488b4db8")  # child process handle + INFINITE
    for rva, value in [(0x10a40, r"tools\eye_eula\EyeEULA.exe"), (0x10a28, "-batchmode")]:
        encoded = (value + "\0").encode("utf-16le")
        assert sdk.get_data(rva, len(encoded)) == encoded
    assert not any(b"Mutex" in (s.name or b"") for d in sdk.DIRECTORY_ENTRY_IMPORT for s in d.imports)

    # sr_runtime has an apparent EULA call, but the sole return from its predicate
    # sets AL to 0 or 1 using SETE. No result can satisfy the caller's CMP AL,2.
    expect(runtime.get_data(0xd4ec, 9), 0, "e83f1b0000 3c02 755d")
    expect(runtime.get_data(0xf0a3, 16), 0, "e89881ffff 83f802 0f94c0 4883c438 c3")
    import_call(runtime, 0xd54b, "ShellExecuteW")
    cases = []
    for before, after, enabled, expected in [(0, 0, 0, 1035), (0, 2, 1, 1035), (0, 1, 0, 1034),
                                              (0, 1, 1, "continue initialization"), (1, 1, 0, 1034),
                                              (1, 1, 2, 1034), (1, 1, 1, "continue initialization")]:
        row = replay_sdk_gate(sdk, before, after, enabled)
        assert row["outcome"] == expected and row["invoked_companion"] == (before != 1)
        cases.append(row)
    return {"reference": "VIVE SRanipal 1.3.1.1",
            "installer_profile": {"sha256": template_digest, "UserConfig": defaults},
            "dashboard": inspect_dashboard(load_pe(dash / "Managed/Assembly-CSharp.dll", DASHBOARD),
                                           read_objects(dash / "level0", DASHBOARD_SCENE)[2]),
            "agreement": inspect_agreement(load_pe(agreement / "Managed/Assembly-CSharp.dll", AGREEMENT),
                                           read_objects(agreement / "level0", AGREEMENT_SCENE)[2]),
            "legacy_initial_agreement_gate": cases,
            "runtime_desktop_autolaunch": {"apparent_shell_execute_rva": "0xd54b",
                "predicate": "0xf0a8..0xf0b2 returns AL=0 or AL=1; 0xd4f1 requires AL=2",
                "reachable_through_this_call_site": False},
            "reference_sha256": {"dashboard_managed": DASHBOARD, "dashboard_scene": DASHBOARD_SCENE,
                "companion_managed": AGREEMENT, "companion_scene": AGREEMENT_SCENE, "sdk": SDK, "runtime": RUNTIME},
            "rea_evidence": {
                "dashboard_members": "ev_fbcb5a9adef52a81628e1294b7d4c37144359c976353d8cc5b5de8bedd64a40c",
                "companion_members": "ev_fbc27109ffa87613f255f976deb284f80762c40d2341109a7d0dd82b29e5837c",
                "overlay_members": "ev_a22fca929ed19b29ec05ef842e366d9a339f22566180bfe3d8c6f5bff750b5d0",
                "sdk_exports": "ev_d8cdd5a74dc2a455834aa4b42cf3f02211bb0fd3e883396063e5347499194ffe",
                "runtime_exports": "ev_5a755d104faa5b4c2350468265f02a4235d7da55a9aef24fbd80a26085623475"},
            "scope": "Unity scene and CIL inspection plus offline emulation of original x64 status gate with mocked settings and process launcher"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="extracted SourceDir/SRanipal directory")
    print(json.dumps(verify(parser.parse_args().root), indent=2))
