#!/usr/bin/env python3
"""Verify the 1.3.1.1 desktop power probe's interface profile and GET report."""
import argparse
import json
from pathlib import Path
import re
import struct

from unicorn import UC_HOOK_CODE
from unicorn.x86_const import (
    UC_X86_REG_EAX, UC_X86_REG_EDI, UC_X86_REG_ESI, UC_X86_REG_R8, UC_X86_REG_R12,
    UC_X86_REG_RAX, UC_X86_REG_RBP, UC_X86_REG_RCX, UC_X86_REG_RDX,
    UC_X86_REG_RIP, UC_X86_REG_RSP,
)
from verify_dashboard_agreement import import_call, load_pe
from verify_runtime_eye_settings import branch, import_name, thunk
from verify_runtime_power_signal import BASE, BP, DIGEST, RAM, RETURN, SP, bounded, machine, returned


def interface_profile(pe):
    # The CRT initializes global C++ strings for the key names. The probe
    # copies them alongside literal values into seven key/value objects.
    pointers = [
        (0x1124,0x1141,0x7226,0x7251), (0x1184,0x11a1,0x7281,0x72b2),
        (0x1244,0x1261,0x72e5,0x7316), (0x12a4,0x12c1,0x7349,0x737a),
        (0x1304,0x1321,0x73ad,0x73de), (0x11e4,0x1201,0x7411,0x7442),
        (0x1364,0x1381,0x7475,0x74a6),
    ]
    profile = {}
    for dest, name, source, value in pointers:
        assert branch(pe, dest, b'\x48\x8d\x0d') == branch(pe, source, b'\x48\x8d\x15')
        key = pe.get_string_at_rva(branch(pe, name, b'\x48\x8d\x15')).decode()
        profile[key] = pe.get_string_at_rva(branch(pe, value, b'\x48\x8d\x15')).decode()
    assert profile == dict(VendorID='0BB4', ProductID='0309', Usage='0001', UsagePage='FF00',
                           ProductName='VIVE Pro', ReportID='4', DeviceName='VIVE Pro#1')
    for site, name in [(0x25046,'HidD_GetHidGuid'), (0x2505c,'SetupDiGetClassDevsW'),
                       (0x250a3,'SetupDiEnumDeviceInterfaces'), (0x25180,'CreateFileW'),
                       (0x25445,'HidD_GetAttributes'), (0x25bca,'HidD_GetProductString'),
                       (0x25dac,'HidD_GetPreparsedData'), (0x25de4,'HidP_GetCaps'),
                       (0x7799,'strtol'), (0x7843,'HidD_GetFeature'), (0x7a75,'atoi')]:
        import_call(pe, site, name)
    for site in [0x766e,0x25540,0x2556f,0x255fa]:
        assert branch(pe,site,b'\xe8') == {0x766e:0x25250,0x25540:0x25b70,
                                            0x2556f:0x11950,0x255fa:0x25d10}[site]
    assert pe.get_data(0x25495,4) == bytes.fromhex('663b4504')
    assert pe.get_data(0x254d0,4) == bytes.fromhex('663b4506')
    assert pe.get_data(0x25762,3) == bytes.fromhex('3b4340')
    assert pe.get_data(0x25889,2) == bytes.fromhex('3b03')
    return profile


def product_match(pe, product):
    uc = machine(pe)
    expected = b'VIVE Pro'
    actual = product.encode('ascii')
    for pos, raw in [(RAM+0x5000,expected),(RAM+0x5100,actual)]:
        uc.mem_write(pos,raw.ljust(16,b'\0')+struct.pack('<QQ',len(raw),15))
    uc.mem_write(SP,struct.pack('<Q',RETURN))
    uc.reg_write(UC_X86_REG_RSP,SP)
    uc.reg_write(UC_X86_REG_RCX,RAM+0x5000)
    uc.reg_write(UC_X86_REG_RDX,RAM+0x5100)
    target = branch(pe,0x1198b,b'\xe8')
    thunk(pe,target,'memcmp')
    def compare(machine,addr,size,ctx):
        if addr == BASE+target:
            count = machine.reg_read(UC_X86_REG_R8)
            a = bytes(machine.mem_read(machine.reg_read(UC_X86_REG_RCX),count))
            b = bytes(machine.mem_read(machine.reg_read(UC_X86_REG_RDX),count))
            returned(machine,(a>b)-(a<b))
    uc.hook_add(UC_HOOK_CODE,compare)
    bounded(uc,BASE+0x11950,RETURN,80)
    matched = bool(uc.reg_read(UC_X86_REG_EAX) & 255)
    assert matched == (actual == expected)
    return matched


def replay(pe, opened, api_success, version, identity, report_id):
    uc = machine(pe)
    uc.reg_write(UC_X86_REG_RSP, SP)
    uc.reg_write(UC_X86_REG_RBP, BP)
    uc.reg_write(UC_X86_REG_R12, 2**64-1)
    uc.reg_write(UC_X86_REG_EDI, 0)
    uc.reg_write(UC_X86_REG_ESI, 4)  # decimal ReportID for the selected VIVE Pro#1 profile
    out = RAM + 0x9000
    uc.mem_write(out, struct.pack('<ii',-1,0))
    uc.mem_write(BP-0x20,struct.pack('<Q',out))
    uc.mem_write(BP-0x10,struct.pack('<Q',out+4))
    uc.mem_write(BP+0x4c0,struct.pack('<qq',-1,41 if opened else -1))
    slots = {}
    for index, (site, name) in enumerate([(0x7843,'HidD_GetFeature'),(0x7a75,'atoi'),(0x7f99,'CloseHandle')]):
        slot = branch(pe,site,b'\xff\x15')
        assert import_name(pe,slot)[1] == name
        slots[name] = RAM + (index+1)*16
        uc.mem_write(BASE+slot,struct.pack('<Q',slots[name]))
    requests = []
    suffixes = []
    next_alloc = RAM+0x3000

    def sso(where, value):
        assert len(value) <= 15
        uc.mem_write(where,value.ljust(16,b'\0')+struct.pack('<QQ',len(value),15))

    def hook(machine,addr,size,ctx):
        nonlocal next_alloc
        rva = addr-BASE
        dst = machine.reg_read(UC_X86_REG_RCX)
        src = machine.reg_read(UC_X86_REG_RDX)
        if rva == 0x24f30:
            returned(machine,int(opened))
        elif addr == BASE+0x7637:
            # Selection table checked above. Enter with its resolved report ID.
            machine.reg_write(UC_X86_REG_RIP, BASE+0x77a1)
        elif rva == 0x26f60:
            assert dst == 64
            returned(machine,next_alloc)
            next_alloc += 128
        elif addr == slots['HidD_GetFeature']:
            assert dst == 41 and machine.reg_read(UC_X86_REG_R8) == 64
            request = bytes(machine.mem_read(src,64))
            assert request == bytes.fromhex('048729') + bytes(61)
            requests.append(request)
            if api_success:
                response = bytearray(64)
                response[0] = report_id
                struct.pack_into('<I',response,12,version)
                response[22] = identity
                machine.mem_write(src,bytes(response))
            returned(machine,int(api_success))
        elif rva in (0x6f40,0x11b60,0xd390):
            # These build the four-byte "Release Version" diagnostic only.
            sso(dst,b'')
            returned(machine,dst)
        elif rva == 0x7080:
            # Replace the MSVC ostream only. The actual parser selects its
            # final six characters and passes that substring to CRT atoi.
            value = f'{src:016X}'.encode()
            buf = RAM+0x4800
            machine.mem_write(buf,value+b'\0')
            machine.mem_write(dst,struct.pack('<QQQQ',buf,0,16,31))
            returned(machine,dst)
        elif rva == 0x16a0:
            sso(dst,bytes(machine.mem_read(src,machine.reg_read(UC_X86_REG_R8))))
            returned(machine,dst)
        elif addr == slots['atoi']:
            raw = bytes(machine.mem_read(dst,7)).split(b'\0')[0]
            suffixes.append(raw.decode())
            digits = re.match(rb'[0-9]+',raw)
            returned(machine,int(digits[0]) if digits else 0)
        elif rva == 0x26710:
            returned(machine,machine.reg_read(UC_X86_REG_RAX))  # cookie check preserves EAX
        elif addr == slots['CloseHandle'] or rva in (0x26778,0x26770,0x26220,0x1550,0xc680):
            returned(machine,0)

    uc.hook_add(UC_HOOK_CODE,hook)
    bounded(uc,BASE+0x75da,BASE+0x8054,1200)
    result = uc.reg_read(UC_X86_REG_EAX)
    status = struct.unpack('<i',struct.pack('<I',result))[0]
    outputs = list(struct.unpack('<ii',uc.mem_read(out,8)))
    expected_version = re.match(r'\d+', f'{version:06X}'[-6:])
    expected = int(expected_version[0]) if expected_version else 0
    assert status == (0 if opened else -1), (opened,api_success,status,outputs,suffixes)
    assert outputs == (([expected,identity] if api_success else [0,0]) if opened else [-1,0])
    assert len(requests) == int(opened)
    return dict(opened=opened, simulated_GetFeature_result=api_success if opened else None,
                response_version_word=hex(version) if api_success else None,
                response_report_id=report_id if api_success else None,
                response_byte_22=identity if api_success else None, feature_reads=len(requests),
                version_suffix_passed_to_atoi=suffixes, output_dwords=outputs, return_status=status)


def verify(root):
    pe = load_pe(root/'eye_camera_device/vive_pro_eye/libEChipConnection.dll',DIGEST)
    profile = interface_profile(pe)
    # Verify the only formatting substitution used in the firmware-number branch.
    assert pe.get_data(0x70e8,5) == bytes.fromhex('ba10000000')  # setw(16)
    assert pe.get_data(0x70e0,8) == bytes.fromhex('c6840ca800000030')  # '0' fill
    assert pe.get_data(0x2640,7) == bytes.fromhex('816118fff9ffff')  # basefield clear
    assert pe.get_data(0x264a,7) == bytes.fromhex('81491800080000')  # hexadecimal
    assert pe.get_data(0x7a29,4) == bytes.fromhex('488d50fa')
    products = {name: product_match(pe,name) for name in ('VIVE Pro','Vive Pro','VIVE Pro Eye','VIVE Pro#1')}
    cases = [replay(pe,*case) for case in [(False,False,0,0,4), (True,False,0,0,4),
                                           (True,True,0x10123456,1,4), (True,True,0x11abcdef,3,4),
                                           (True,True,0xae123a55,7,9)]]
    return {'libEChipConnection.dll_sha256': DIGEST, 'probe_rva':'0x7190',
            'interface_profile':profile, 'product_comparison_trials':products, 'open_and_matching': {
                'enumeration':'0x24f30 walks HID device interfaces, opens a candidate shared read/write, overlapped, OPEN_EXISTING (0x2515b..0x25180), and applies 0x253f0.',
                'match':'Vendor and product IDs from HidD_GetAttributes at 0x25445; product-string equality at 0x2556f; usage page and usage derived from HidP_GetCaps and compared at 0x25762/0x25889.',
                'report_selection':'The matcher stores DeviceName at 0x2594e. The probe fetches the matched name at 0x766e and converts its profile ReportID using base-10 strtol at 0x7799. VIVE Pro#1 is an internal profile name.'},
            'seeded_feature_get': {'bytes':64,'prefix_hex':'04 87 29','trailing_zeros':61,
                                   'Win32_call_rva':'0x7843','boolean_result_used':False,
                                   'success_output_0':'low-six hex digits of little-endian DWORD at report offset 12, parsed by decimal-prefix atoi',
                                   'success_output_1':'raw unsigned report byte at offset 22'},
            'trials':cases, 'limits':'Offline replay substitutes candidate-open outcome, resolved profile, C++ formatting, CRT calls and Win32 feature I/O. The original instructions allocate/fill the 64-byte GET buffer, copy returned bytes, select the six-character suffix, store outputs and return status. No physical report, descriptors, operating-system behavior or headset identity was observed.',
            'linux_boundary':'The selected USB hidraw fd can replace Windows enumeration when physical-port binding, 0bb4:0309, collection 0xff00:1 and product string VIVE Pro are verified. The existing native/headset_identity.c uses the same 64-byte GET_FEATURE seed, but additionally requires a complete result and identity byte 1. That stricter SDK predicate is distinct from this desktop power preflight. A HID SET_FEATURE is unnecessary for this probe.'}


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('root',type=Path)
    print(json.dumps(verify(cli.parse_args().root),indent=2))
