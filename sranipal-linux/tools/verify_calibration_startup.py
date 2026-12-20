"""Verify the Windows on-connect profile decision and profile-change storage path."""
import argparse
import hashlib
import json
import struct
from pathlib import Path
import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import (
    UC_X86_REG_EAX, UC_X86_REG_ECX, UC_X86_REG_EBP, UC_X86_REG_EDI, UC_X86_REG_EIP, UC_X86_REG_ESI, UC_X86_REG_ESP,
)
from verify_tobii_wire_status import wire_parser_result
from sranipal_linux.calibration_restore import startup_profile_action
from sranipal_linux.tobii_commands import calibration_apply, calibration_retrieve, calibration_start, calibration_stop

DIGEST = '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'


def verify(path, *, backend='python'):
    if backend == 'rust':
        from sranipal_linux.rust_calibration_profile import startup_profile_action as decide
    elif backend == 'python':
        decide = startup_profile_action
    else:
        raise ValueError('Select the python or rust backend')
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != DIGEST:
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=data)
    image = pe.get_memory_mapped_image()
    base = pe.OPTIONAL_HEADER.ImageBase

    def check(address, expected):
        if image[address-base:address-base+len(expected)] != expected:
            raise AssertionError(f'Unexpected bytes at {address:#x}')

    def call(at, target):
        check(at, b'\xe8'+struct.pack('<i', target-at-5))

    check(0x6d6cd4, b'on_connected\0')
    check(0x6d6840, b'start_syncronize_calibrations\0')
    call(0x61a670, 0x61b9c0)
    check(0x61bb85, bytes.fromhex('ff90e0000000'))
    check(0x6dad94+0xe0, struct.pack('<I',0x63b4c0))
    call(0x63b5eb,0x40ed70)
    call(0x61bd80,0x40ee30)
    call(0x61be1f,0x40ef00)
    check(0x61bdbf, bytes.fromhex('85c00f8597000000'))
    check(0x61d841, bytes.fromhex('898694c10100c68669af000001'))
    call(0x61d406,0x61db70)
    check(0x61db98, bytes.fromhex('85ff0f8479010000'))
    check(0x61dc0c, bytes.fromhex('3bd70f8405010000'))
    check(0x61dc2f, b'\x68'+struct.pack('<I',0x61dda0)+bytes.fromhex('ff90e4000000'))
    check(0x6dad94+0xe4, struct.pack('<I',0x63b260))
    call(0x63b327,0x40eb30)
    call(0x61dde4,0x632650)
    call(0x61ddfa,0x6324c0)
    check(0x6d64fc,b'Commited new calibration with ID %u, size %d\0')

    vm = Uc(UC_ARCH_X86,UC_MODE_32)
    vm.mem_map(base,(len(image)+4095)&~4095)
    vm.mem_write(base,image)
    branches = {0x61bef3:'unchanged',0x61bcd5:'start_stop',0x61bab3:'apply'}
    for address in branches:
        vm.hook_add(UC_HOOK_CODE, lambda cpu,*_:cpu.emu_stop(), begin=address,end=address)
    ids = (0,1,37,0x7fffffff,0x80000000,0xffffffff)
    for device in ids:
        for local in ids:
            vm.reg_write(UC_X86_REG_ESI,device)
            vm.reg_write(UC_X86_REG_EAX,local)
            vm.emu_start(0x61baa3,0x61bf58,count=12)
            branch = branches[vm.reg_read(UC_X86_REG_EIP)]
            if branch != decide(device,local):
                raise AssertionError(f'Startup profile decision differs for {device:#x}, {local:#x}')
    # Resume the original immediately after the virtual profile apply returns.
    # The original error path logs the status and returns to on_connected.
    # Execute through the next on_connected call using a synthetic x86 stack.
    call(0x61a67a, 0x61bf60)
    check(0x61bc95, b'\x68'+struct.pack('<I',0x6d69a8))
    check(0x6d69a8, b'Tracker error %s while syncronizing calibrations on tracker %s\0')
    scratch = 0x10000000
    vm.mem_map(0, 0x1000)  # Previous exception-handler pointer, FS:0.
    vm.mem_map(scratch, 0x4000)
    child_frame, parent_frame, context = scratch+0x1000, scratch+0x2000, scratch+0x3000
    vm.mem_write(context+8,struct.pack('<I',context+0x80))
    logs = []
    def diagnostic_call(cpu, address, size, user_data):
        if address == 0x61f5e0:
            logs.append(address)
        sp = cpu.reg_read(UC_X86_REG_ESP)
        ret, = struct.unpack('<I', cpu.mem_read(sp,4))
        cpu.reg_write(UC_X86_REG_ESP, sp+4)
        cpu.reg_write(UC_X86_REG_EAX, 0)
        cpu.reg_write(UC_X86_REG_EIP, ret)
    for address in (0x5d1410, 0x631440, 0x61f5e0):
        vm.hook_add(UC_HOOK_CODE, diagnostic_call, begin=address, end=address)
    # Transaction 4 is the connection-loss path, separate from a device refusal.
    statuses = [1,2,3,7,9,10,11]
    for status in statuses:
        logs.clear()
        vm.mem_write(child_frame,struct.pack('<II',parent_frame,0x61a675))
        for reg, value in ((UC_X86_REG_ESP,child_frame-0x160), (UC_X86_REG_EBP,child_frame),
                           (UC_X86_REG_EDI,context), (UC_X86_REG_EAX,status)):
            vm.reg_write(reg,value)
        vm.emu_start(0x61bb8b,0x61bf60,count=256)
        if (vm.reg_read(UC_X86_REG_EIP) != 0x61bf60 or vm.reg_read(UC_X86_REG_EAX) != status
                or vm.mem_read(vm.reg_read(UC_X86_REG_ESP),4) != struct.pack('<I',0x61a67f)
                or logs != [0x61f5e0]):
            raise AssertionError(f'Connection setup did not continue after apply status {status}')
    # The same device Stop operation is used by startup and the SDK property.
    # Only the latter gives the raw state error its operation-specific meaning.
    check(0x62858d, b'\x68' + struct.pack('<I', 0x6d8240))
    check(0x6d8240, b'Cannot stop calibration on device %s when calibration has not been started\0')
    call(0x61be37, 0x63fd80)
    call(0x63fe14, 0x641520)
    sp = child_frame - 0x160
    statuses_from_stop = {}
    for wire, expected in ((0x20000508, 9), (0x20000502, 7)):
        parser = wire_parser_result(vm, wire)
        vm.mem_write(sp, struct.pack('<I', 0x61be3c))
        vm.reg_write(UC_X86_REG_ESP, sp)
        vm.reg_write(UC_X86_REG_ECX, parser)
        vm.emu_start(0x641520, 0x61be3c, count=64)
        transaction = vm.reg_read(UC_X86_REG_EAX)
        if vm.reg_read(UC_X86_REG_EIP) != 0x61be3c or transaction != expected:
            raise AssertionError('Unexpected original Stop parser-to-transaction result')
        if transaction == 9:
            vm.reg_write(UC_X86_REG_EDI, transaction)
            vm.emu_start(0x628555, 0x62858d, count=64)
            if vm.reg_read(UC_X86_REG_EIP) != 0x62858d:
                raise AssertionError('Explicit Stop error did not select calibration-not-started diagnostic')
        statuses_from_stop[hex(wire)] = transaction
    # The original wait helper receives a null reply in this separate branch.
    # After logging, its local error is also 7. That value alone cannot
    # establish whether the tracker performed Stop.
    vm.hook_add(UC_HOOK_CODE, diagnostic_call, begin=0x640860, end=0x640860)
    vm.reg_write(UC_X86_REG_ESP, sp)
    vm.reg_write(UC_X86_REG_EBP, child_frame)
    vm.reg_write(UC_X86_REG_EAX, 0)
    vm.emu_start(0x63fdae, 0x63fe1b, count=128)
    no_reply_status = vm.reg_read(UC_X86_REG_EDI)
    if vm.reg_read(UC_X86_REG_EIP) != 0x63fe1b or no_reply_status != 7:
        raise AssertionError('Unexpected original null Stop response result')
    for status in statuses:
        vm.mem_write(child_frame, struct.pack('<II', parent_frame, 0x61a675))
        vm.mem_write(child_frame - 13, b'\x00')
        vm.reg_write(UC_X86_REG_ESP, sp)
        vm.reg_write(UC_X86_REG_EBP, child_frame)
        vm.reg_write(UC_X86_REG_EAX, status)
        vm.emu_start(0x61be3c, 0x61bf60, count=128)
        if (vm.reg_read(UC_X86_REG_EIP) != 0x61bf60 or vm.reg_read(UC_X86_REG_EAX) != 0
                or vm.mem_read(vm.reg_read(UC_X86_REG_ESP), 4) != struct.pack('<I', 0x61a67f)):
            raise AssertionError(f'Connection setup did not continue after Stop status {status}')
    return {'service_sha256':DIGEST,'startup_cases':len(ids)**2,
            'startup_decision_va':'0x61baa3','startup_usb_apply':calibration_apply(1,b'x',backend=backend).opcode,
            'startup_empty_local_usb_sequence':[calibration_start(1,backend=backend).opcode,calibration_stop(2,backend=backend).opcode],
            'profile_update_handler_va':'0x61db70','retrieve_opcode':calibration_retrieve(1,backend=backend).opcode,
            'storage_callback_va':'0x61dda0',
            'rejected_apply':{'platform_statuses':statuses,'error_log_call':'0x61bcba',
                              'on_connected_resume':'0x61a675','next_connection_setup_call':'0x61bf60'},
            'startup_stop':{'wire_to_transaction':statuses_from_stop, 'null_reply_transaction':no_reply_status,
                            'not_started_log_format_va':'0x6d8240', 'stop_completion_va':'0x61be3c',
                            'platform_statuses_returning_zero_to_on_connected':statuses,
                            'next_connection_setup_call':'0x61bf60'},
            'scope':'Original startup decisions, post-apply and post-Stop branches, and Stop error decoding. '
                    'Diagnostic helpers were stubbed. No physical device or calibration data was used.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', type=Path)
    parser.add_argument('--backend', choices=('python', 'rust'), default='python')
    args = parser.parse_args()
    print(json.dumps(verify(args.service, backend=args.backend), indent=2))
