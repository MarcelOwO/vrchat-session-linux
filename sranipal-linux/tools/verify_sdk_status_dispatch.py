#!/usr/bin/env python3
"""Execute the original GetStatus entry point and its GetModuleInfo client call.

Only the transport response, free and security-cookie helpers are substituted.
The original initialized-state, selector dispatch, packet builder, response copy,
return code and output mapping instructions execute without device/socket I/O.
"""
import argparse
import hashlib
import json
import struct
from pathlib import Path


EXPECTED = {
    "SRanipal.dll": "58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e",
    "ViveSR_Client.dll": "68bd2d936f6ea29d6202ff7149bdb9dc73512295dd00fb9df8b10df8d750a69a",
}


def verify(directory):
    import pefile
    from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
    from unicorn.x86_const import (UC_X86_REG_RAX, UC_X86_REG_RCX,
                                   UC_X86_REG_RDX, UC_X86_REG_RSP,
                                   UC_X86_REG_RIP, UC_X86_REG_R8,
                                   UC_X86_REG_R9)

    sdk, client = 0x180000000, 0x190000000
    stack = 0x20000000
    end, output, response_address = stack+0x3000, stack+0x4000, stack+0x5000
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    hashes = {}
    for name, base in (("SRanipal.dll", sdk), ("ViveSR_Client.dll", client)):
        blob = (Path(directory)/name).read_bytes()
        hashes[name] = hashlib.sha256(blob).hexdigest()
        if hashes[name] != EXPECTED[name]:
            raise ValueError(f"Unexpected reference {name}")
        pe = pefile.PE(data=blob)
        pe.relocate_image(base)
        uc.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage+4095) & ~4095)
        uc.mem_write(base, pe.get_memory_mapped_image())
    uc.mem_map(stack, 0x10000)
    uc.mem_write(sdk+0x103a0, struct.pack("<Q", client+0x6510))
    case, calls = {}, []

    def return_from_call():
        sp = uc.reg_read(UC_X86_REG_RSP)
        address, = struct.unpack("<Q", uc.mem_read(sp, 8))
        uc.reg_write(UC_X86_REG_RSP, sp+8)
        uc.reg_write(UC_X86_REG_RIP, address)

    def hook(uc, address, size, _):
        if address == end:
            uc.emu_stop()
        elif address == client+0x2e90:
            packet = bytes(uc.mem_read(uc.reg_read(UC_X86_REG_RCX),
                                       uc.reg_read(UC_X86_REG_RDX)))
            calls.append({"length": len(packet),
                          "module": struct.unpack_from("<H", packet, 8)[0],
                          "command": struct.unpack_from("<H", packet, 6)[0]})
            response = bytearray(24)
            struct.pack_into("<i", response, 0, case["error"])
            struct.pack_into("<h", response, 8, case["state"])
            uc.mem_write(response_address, bytes(response))
            uc.mem_write(uc.reg_read(UC_X86_REG_R8), struct.pack("<Q", response_address))
            uc.mem_write(uc.reg_read(UC_X86_REG_R9), struct.pack("<I", len(response)))
            uc.reg_write(UC_X86_REG_RAX, 0)
            return_from_call()
        elif address in (sdk+0xc740, client+0xd4e0, client+0xd504):
            return_from_call()

    uc.hook_add(UC_HOOK_CODE, hook)
    selectors = (-2147483648, -1, 0, 1, 2, 3, 4, 9, 65536, 2147483647)
    states = (-32768, -1, 0, 1, 2, 3, 4, 32767)
    errors = (0, 1, 1011, -2)
    count = 0
    for initialized in (False, True):
        for null in (False, True):
            for selector in selectors:
                for state in states:
                    for error in errors:
                        case.update(error=error, state=state)
                        calls.clear()
                        uc.mem_write(stack, bytes([0xa5])*0x2000)
                        sp = stack+0x1008
                        uc.mem_write(sp, struct.pack("<Q", end))
                        uc.mem_write(output, struct.pack("<i", 99))
                        uc.mem_write(sdk+0x16a01, bytes([initialized]))
                        uc.mem_write(sdk+0x16a14, struct.pack("<i", 17))
                        uc.mem_write(sdk+0x16a04, struct.pack("<i", 23))
                        uc.mem_write(client+0x16cb0, struct.pack("<Q", int(initialized)))
                        uc.reg_write(UC_X86_REG_RSP, sp)
                        uc.reg_write(UC_X86_REG_RCX, selector & 0xffffffff)
                        uc.reg_write(UC_X86_REG_RDX, 0 if null else output)
                        uc.emu_start(sdk+0x7ba0, end, count=500)
                        if uc.reg_read(UC_X86_REG_RIP) != end:
                            raise AssertionError("GetStatus did not return within instruction limit")
                        actual = uc.reg_read(UC_X86_REG_RAX) & 0xffffffff
                        if actual >= 2**31:
                            actual -= 2**32
                        value, = struct.unpack("<i", uc.mem_read(output, 4))
                        expected = -2 if not initialized else 1004 if null else error
                        expected_value = (99 if not initialized or null else
                                          1 if state in (1, 3) else 2 if state == 2 else 0)
                        expected_calls = [] if not initialized or null else [{
                            "length": 34, "command": 21,
                            "module": 17 if selector == 0 else 23 if selector == 1 else 0,
                        }]
                        if (actual, value, calls) != (expected, expected_value, expected_calls):
                            raise AssertionError((initialized, null, selector, state, error,
                                                  actual, value, calls))
                        count += 1
    return {
        "source_sha256": hashes,
        "cases": count,
        "selectors": selectors,
        "signed_module_states": states,
        "peer_errors": errors,
        "method": ("Unicorn executes complete original SRanipal GetStatus and relocated "
                   "ViveSR_Client GetModuleInfo; only transport response allocation, free and "
                   "security-cookie helpers are substituted. No device or socket I/O."),
        "sdk_entry_rva": "0x7ba0",
        "client_entry_rva": "0x6510",
        "selected_module_ids": {"0": 17, "1": 23, "other": 0},
        "cold_return": -2,
        "null_after_initial_return": 1004,
        "query_return_preserved": True,
        "query_response_state_always_mapped": True,
        "unchanged_output_for_cold_or_null": True,
        "all_cases_match": True,
        "scope_limits": [
            "Controlled returned module records and initialized global fields; the original "
            "runtime module table and error reply construction are not executed.",
            "No hardware or actual socket transport.",
            "An uninitialized client with initialized SDK is excluded because original "
            "GetStatus reads uninitialized stack state after the client's -2 return.",
        ],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sdk_directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = verify(args.sdk_directory)
    args.output.write_text(json.dumps(report, indent=2)+"\n")
    print(json.dumps(report, indent=2))
