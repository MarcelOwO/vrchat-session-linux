#!/usr/bin/env python3
"""Bounded original facial selector replay at Windows enumeration-helper edges.

The classifier loop is executed from the hash-pinned LCameraModule.dll. Camera
ID/name lookup and CRT strcmp are mocked. No DLL loading, DirectShow, process
launch, physical enumeration, or device access occurs. Linux sysfs identity and
ambiguity policy are adaptations, not Windows API behavior.
"""
from __future__ import annotations
import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX, UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8, UC_X86_REG_RSP, UC_X86_REG_RBP, UC_X86_REG_RSI, UC_X86_REG_RDI, UC_X86_REG_R15, UC_X86_REG_RIP

EXPECTED_SHA256='9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77'
REA_EVIDENCE='ev_589c04e7b166c4da0a896f39047d16d2ef7dbe26e95c3bd0be6ab21735594716'
PREFERRED=b'HTC Multimedia Camera'
FALLBACK=b'USB Camera-OV580'

@dataclass(frozen=True)
class Camera:
    vendor:int=0
    product:int=0
    name:bytes=b''
    id_status:int=1
    name_status:int=1

@dataclass(frozen=True)
class Selection:
    index:int|None
    calls:tuple[tuple[str,int],...]


def _checked(cameras):
    cameras=tuple(cameras)
    if len(cameras)>128:raise ValueError('At most 128 scripted cameras')
    for camera in cameras:
        if not isinstance(camera,Camera):raise TypeError('Expected Camera')
        for number in (camera.vendor,camera.product):
            if type(number) is not int or not 0<=number<=65535:raise ValueError('Expected u16 IDs')
        for status in (camera.id_status,camera.name_status):
            if type(status) is not int or not -(1<<31)<=status<(1<<31):raise ValueError('Expected signed i32 helper status')
        if not isinstance(camera.name,bytes) or len(camera.name)>199:raise ValueError('Bounded helper name bytes required')
    return cameras


def reference_selection(path,cameras):
    """Return selected enumeration index and complete helper-call order."""
    cameras=_checked(cameras);blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED_SHA256:raise ValueError('Unexpected original DLL')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    if base!=0x180000000:raise ValueError('Unexpected image base')
    imports={item.address:item.name for lib in pe.DIRECTORY_ENTRY_IMPORT for item in lib.imports}
    if imports.get(base+0x82a0)!=b'strcmp' or pe.get_data(0x79ac,6)!=bytes.fromhex('ff25ee080000'):
        raise AssertionError('Unexpected comparison thunk')
    if pe.get_string_at_rva(0x88b8)!=PREFERRED or pe.get_string_at_rva(0x88d0)!=FALLBACK:
        raise AssertionError('Unexpected source names')
    vm=Uc(UC_ARCH_X86,UC_MODE_64)
    vm.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    vm.mem_write(base,pe.get_memory_mapped_image())
    stack=0x20000000;vm.mem_map(stack,0x10000)
    vm.reg_write(UC_X86_REG_RSP,stack+0x7000);vm.reg_write(UC_X86_REG_RBP,stack+0x8000)
    vm.reg_write(UC_X86_REG_RSI,len(cameras));vm.reg_write(UC_X86_REG_R15,0)
    calls=[];selected=[]
    def cstring(pointer):
        # Both source literal and scripted destination fit in 200 bytes.
        return bytes(vm.mem_read(pointer,200)).split(b'\0',1)[0]
    def hook(cpu,address,_size,_user):
        if address==base+0x2c17:
            selected.append(cpu.reg_read(UC_X86_REG_RDI)&0xffffffff);cpu.emu_stop();return
        if address==base+0x2e21:
            selected.append(None);cpu.emu_stop();return
        if address in (base+0x1d60,base+0x2080,base+0x79ac):
            index=cpu.reg_read(UC_X86_REG_RCX)&0xffffffff
            if address==base+0x79ac:
                left=cstring(cpu.reg_read(UC_X86_REG_RCX));right=cstring(cpu.reg_read(UC_X86_REG_RDX))
                status=(left>right)-(left<right)
            else:
                if index>=len(cameras):raise AssertionError('Unexpected lookup index')
                camera=cameras[index]
                if address==base+0x1d60:
                    calls.append(('id',index))
                    cpu.mem_write(cpu.reg_read(UC_X86_REG_RDX),struct.pack('<H',camera.vendor))
                    cpu.mem_write(cpu.reg_read(UC_X86_REG_R8),struct.pack('<H',camera.product))
                    status=camera.id_status
                else:
                    calls.append(('name',index))
                    cpu.mem_write(base+0xc8d0,camera.name+b'\0')
                    status=camera.name_status
            cpu.reg_write(UC_X86_REG_RAX,status&0xffffffff)
            sp=cpu.reg_read(UC_X86_REG_RSP)
            cpu.reg_write(UC_X86_REG_RIP,struct.unpack('<Q',cpu.mem_read(sp,8))[0]);cpu.reg_write(UC_X86_REG_RSP,sp+8)
        elif not base+0x2b6a<=address<=base+0x2c16:
            raise AssertionError(f'Unexpected instruction {address:#x}')
    vm.hook_add(UC_HOOK_CODE,hook)
    vm.emu_start(base+0x2b6a,base+0x2e22,timeout=1_000_000,count=100_000)
    if len(selected)!=1:raise AssertionError('Selector did not terminate within bounded execution')
    return Selection(selected[0],tuple(calls))


def model_selection(cameras):
    cameras=_checked(cameras);calls=[]
    for i,c in enumerate(cameras):
        calls.append(('id',i))
        if c.id_status>0 and (c.vendor,c.product)==(0xbb4,0x321):return Selection(i,tuple(calls))
        calls.append(('name',i))
        if c.name_status>0 and c.name.split(b'\0',1)[0]==PREFERRED:return Selection(i,tuple(calls))
    for i,c in enumerate(cameras):
        calls.append(('name',i))
        if c.name_status>0 and c.name.split(b'\0',1)[0]==FALLBACK:return Selection(i,tuple(calls))
    return Selection(None,tuple(calls))


def verify(path):
    cases=[]
    def check(name,cameras):
        expected=model_selection(cameras);actual=reference_selection(path,cameras)
        if actual!=expected:raise AssertionError(f'Selector mismatch {name}: {actual} versus {expected}')
        cases.append(dict(name=name,camera_count=len(cameras),selected_index=actual.index,calls=actual.calls))
    check('empty',[])
    for name in [PREFERRED,FALLBACK,PREFERRED.lower(),FALLBACK.lower(),b'x'+PREFERRED,PREFERRED+b'x',b' '+PREFERRED,PREFERRED+b' ',PREFERRED+b'\0suffix',b'Other']:
        for ids in [(0,0),(0xbb4,0x321),(0xbb4,0),(0,0x321),(0x5a9,0x581)]:
            for statuses in [(1,1),(0,1),(-1,1),(1,0),(1,-1),(2,2)]:
                check(f'name={name!r};ids={ids};status={statuses}',[Camera(*ids,name,*statuses)])
    for sequence in [(Camera(name=FALLBACK),Camera(0xbb4,0x321)),(Camera(name=PREFERRED),Camera(0xbb4,0x321)),(Camera(0xbb4,0x321),Camera(name=PREFERRED)),(Camera(name=FALLBACK),Camera(name=FALLBACK)),(Camera(0xbb4,0x321),Camera(0xbb4,0x321))]:
        check('ordered '+repr(sequence),sequence)
    rng=random.Random(7081)
    for n in range(200):
        entries=[Camera(rng.choice([0,0xbb4,0x5a9]),rng.choice([0,0x321,0x581]),rng.choice([PREFERRED,FALLBACK,b'Other',PREFERRED.lower()]),rng.choice([-1,0,1,2]),rng.choice([-1,0,1,2])) for _ in range(rng.randrange(20))]
        check(f'random-{n}',entries)
    check('maximum bounded no matches',[Camera(name=b'Other')]*128)
    from verify_lip_camera_layout import verify as verify_layout
    layout=verify_layout(path)
    return dict(requested_format=dict(media_subtype=layout['requested_windows_media_subtype'],
                                     dimensions=layout['requested_dimensions'],
                                     scope='Hash-pinned static format declarations; not negotiated physical camera format'),
                original_sha256=EXPECTED_SHA256,rea_evidence=REA_EVIDENCE,source_range='0x180002b6a..0x180002c16',
                stop_boundaries=['0x180002c17 selected','0x180002e21 absent'],helper_boundaries=['0x180001d60 numeric IDs','0x180002080 friendly name','0x1800079ac strcmp'],
                case_count=len(cases),cases=cases,
                observed={'priority':'Two passes, first enumerated match in preferred pass, otherwise first fallback match',
                          'preferred':'Positive ID helper status and numeric VID 0x0bb4/PID0x0321, OR positive name helper status and strcmp exact HTC Multimedia Camera',
                          'fallback':'Positive name helper status and strcmp exact USB Camera-OV580; VID05a9/PID0581 alone is not sufficient',
                          'name_comparison':'Case-sensitive C-string equality; no prefix/substring/whitespace trimming; bytes after NUL ignored',
                          'ambiguous':'First matching index; no multiple-match rejection in this selector',
                          'lookup_status':'Signed >0 qualifies; <=0 falls through, not an HRESULT-zero success convention'},
                static_helper_caveat='The original name lookup returns1 after successful class enumeration even when a FriendlyName lookup/conversion does not replace its global buffer; ID lookup can similarly leave output slots unchanged. These error/stale-buffer paths are not executed by this selector-edge replay and should not be reproduced in Linux identity checks.',
                linux_adaptations=['sysfs USB ancestor identity and names instead of DirectShow enumeration','Trim sysfs trailing whitespace/newlines for attribute representation','Explicit selection and ambiguity rejection instead of implicit first matching camera','Read-only per-node QUERYCAP/TRY_FMT and fd identity recheck','Reconnect requires original interface/serial/index; this policy is not established by the Windows selector'],
                scope='Original selector instructions executed with mocked helper responses and CRT comparison; bounded100000 instructions/1second per case. No Windows runtime/device enumeration, physical camera format or reconnect behavior verified.')

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('dll',type=Path);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();result=verify(args.dll);args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(dict(case_count=result['case_count'],source_sha256=result['original_sha256'],output=str(args.output))))
