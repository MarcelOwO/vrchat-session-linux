#!/usr/bin/env python3
"""Exercise the Windows post-stop profile decision and verify its USB call sites."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32, UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_EIP, UC_X86_REG_ESI, UC_X86_REG_ESP

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected platform service')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    def data(va,n):return pe.get_data(va-base,n)
    def call(va,target):
        b=data(va,5)
        if len(b)!=5 or b[0]!=0xe8 or va+5+struct.unpack('<i',b[1:])[0]!=target:
            raise AssertionError(f'Unexpected call at {va:#x}')
    for va,s in ((0x6d8140,b'platmod_command_calibration_stop'),
                 (0x6d8164,b'Checking if calibration needs to be restored'),
                 (0x6d8194,b'No calibrations found'), (0x6d81ac,b'No local calibrations found'),
                 (0x6d687c,b'Restoring calibration from disk, ID: %u, size: %d'),
                 (0x6d81c8,b'No calibration update needed')):
        if data(va,len(s)+1)!=s+b'\0':raise AssertionError(f'Unexpected string at {va:#x}')
    call(0x62813e,0x40ef00);call(0x628156,0x63fd80);call(0x6281d9,0x632260)
    # Failed local-profile lookup logs, then joins the successful stop path.
    branch=data(0x6284d0,5)
    if branch[0]!=0xe9 or 0x6284d5+struct.unpack('<i',branch[1:])[0]!=0x6283bd:
        raise AssertionError('Unexpected failed-profile-lookup stop branch')
    if data(0x628411,2)!=bytes.fromhex('33f6'):
        raise AssertionError('Successful stop result no longer zeroes the return status')
    if struct.unpack('<I',data(0x6dad94+0xe0,4))[0]!=0x63b4c0:
        raise AssertionError('USB tracker restore vtable entry changed')
    call(0x63b5eb,0x40ed70)
    for va,expected in ((0x6281c4,bytes.fromhex('85ff0f8509030000')),
                        (0x6281eb,bytes.fromhex('8b8694c10100')),
                        (0x62825d,bytes.fromhex('3bc70f84ca010000')),
                        (0x6282e6,bytes.fromhex('ff90e0000000')),
                        (0x6283d2,bytes.fromhex('c7868cc1010000000000'))):
        if data(va,len(expected))!=expected:raise AssertionError(f'Unexpected stop path at {va:#x}')
    # Execute from the successful lookup through the actual device/local ID
    # comparison. Stop at the restore call or the common successful return path.
    # Logging helpers are the only calls stubbed in this interval.
    vm=Uc(UC_ARCH_X86,UC_MODE_32)
    image=pe.get_memory_mapped_image()
    vm.mem_map(base,(len(image)+4095)&~4095)
    vm.mem_write(base,image)
    context,stack=0x10000000,0x11001000
    vm.mem_map(context,0x20000)
    vm.mem_map(stack-0x1000,0x2000)
    vm.mem_write(context+8,struct.pack('<I',context+0x100))
    vm.mem_write(context+0x1c150,struct.pack('<I',context+0x200))
    def stub_log(cpu,address,size,user_data):
        sp=cpu.reg_read(UC_X86_REG_ESP)
        ret,=struct.unpack('<I',cpu.mem_read(sp,4))
        cpu.reg_write(UC_X86_REG_ESP,sp+4)
        cpu.reg_write(UC_X86_REG_EAX,0)
        cpu.reg_write(UC_X86_REG_EIP,ret)
    for address in (0x5d1410,0x624fc0):
        vm.hook_add(UC_HOOK_CODE,stub_log,begin=address,end=address)
    complete,apply=0x6283bd,0x6282e6
    for address in (complete,apply):
        vm.hook_add(UC_HOOK_CODE,lambda cpu,*_:cpu.emu_stop(),begin=address,end=address)
    ids=(0,1,37,0x7fffffff,0x80000000,0xffffffff)
    for device_id in ids:
        for local_id in ids:
            vm.mem_write(context+0x1c194,struct.pack('<I',device_id))
            vm.mem_write(stack+0x24,struct.pack('<I',local_id))
            vm.reg_write(UC_X86_REG_ESI,context)
            vm.reg_write(UC_X86_REG_ESP,stack)
            vm.emu_start(0x6281eb,0x6286b9,count=180)
            expected=apply if local_id and local_id!=device_id else complete
            if vm.reg_read(UC_X86_REG_EIP)!=expected:
                raise AssertionError(f'Stop restore differs for {device_id:#x}, {local_id:#x}')
    return {'service_sha256':EXPECTED,'stop_builder':'0x40ef00','stop_handler':'0x62813e',
            'local_profile_lookup':'0x632260','saved_id_comparison':'0x62825d',
            'conditional_virtual_restore_call':'0x6282e6','calibration_active_clear':'0x6283d2',
            'evidence_type':'executed Windows ID comparison, static call sites and embedded diagnostic strings',
            'usb_restore_virtual_target':'0x63b4c0','usb_apply_builder':'0x40ed70',
            'usb_restore_opcode':1110,'failed_local_profile_lookup_joins_success_path':True,'profile_storage_format_recovered':False,
            'executed_after_successful_lookup':{'cases':len(ids)**2,'ids':ids,
                'zero_local_id_always_reaches_no_apply_success':True,'success_path':'0x6283bd',
                'scope':'Original ID decision with synthetic numeric IDs. An unknown Linux device ID is not a Windows input.'},
            'virtual_restore_target_resolved_for_usb_tracker':True,
            'hardware_verified':False,'hardware_commands_sent':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.service)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
