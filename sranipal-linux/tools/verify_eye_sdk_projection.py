#!/usr/bin/env python3
"""Emulate only the source SDK's straight-line expression field assignments."""
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import random
import struct
from sranipal_linux.eye_tracker import EyeExpressionResult
from sranipal_linux.eye_sdk import project_expressions
from sranipal_linux.frames import EyeDataV2

ARTIFACTS={
    'ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7':'1.3.2.0',
    '58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e':'1.3.0.8',
}

def camera_only_poll(dll, digest):
    """Run the two public getters with a camera supplying only its three fields."""
    from verify_sdk_callback_registration import BASE, Machine
    machine = Machine(Path(dll), digest)
    machine.hook(BASE + 0x7230, lambda *_: 0)  # Negative headset identity selects the camera-only path.
    machine.hook(BASE + 0xcf8c, lambda length, *_: machine.alloc(length))
    machine.hook(BASE + 0xc7a8, lambda *_: None)
    machine.hook(BASE + 0xc740, lambda *_: None)
    for offset in (0x16034, 0x16a01, 0x16a20, 0x16a22):
        machine.write(BASE + offset, 'B', 1)
    camera_id = 11
    machine.write(BASE + 0x16a14, 'i', camera_id)
    verbose = bytes((n * 17 + 3) & 255 for n in range(200))
    fields = {1: struct.pack('<i', -8), 2: struct.pack('<i', 31), 3: verbose}
    selections = []

    def camera(module_id, descriptors, count):
        assert module_id == camera_id
        selection = []
        for i in range(count):
            desc = descriptors + i*24
            field, = machine.read(desc + 2, 'H')
            output, = machine.read(desc + 16, 'Q')
            machine.uc.mem_write(output, fields[field])
            selection.append(field)
        selections.append(selection)
        return 0

    machine.imported(0x10390, camera)
    for getter, size in (('GetEyeData', 216), ('GetEyeData_v2', 240)):
        output = machine.alloc(size)
        initial = bytes([0xa5]) * size
        machine.uc.mem_write(output, initial)
        assert machine.call(getter, output) == 0
        expected = bytearray(initial)
        expected[4:12] = fields[1] + fields[2]
        expected[16:216] = verbose
        assert bytes(machine.uc.mem_read(output, size)) == expected
    assert selections == [[3], [1, 2]] * 2
    return {'getters_checked': 2, 'camera_fields_per_getter': [[3], [1, 2]],
            'all_other_caller_bytes_preserved': True}


def verify(dll, *, backend="python"):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_PROT_READ,UC_PROT_WRITE,UC_PROT_EXEC
    from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RDI,UC_X86_REG_RIP
    from unicorn.x86_const import UC_X86_REG_R14, UC_X86_REG_RSI
    blob=Path(dll).read_bytes()
    digest=hashlib.sha256(blob).hexdigest()
    if digest not in ARTIFACTS:raise ValueError('Wrong SDK artifact')
    pe=pefile.PE(data=blob)
    base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095,UC_PROT_READ|UC_PROT_EXEC)
    uc.mem_write(base,pe.get_memory_mapped_image())
    stack,target=0x20000000,0x20001000
    legacy_target=target+0x200
    uc.mem_map(stack,0x2000,UC_PROT_READ|UC_PROT_WRITE)
    rng=random.Random(1320)
    for case in range(500):
        # Vary all measured fields and padding so a write to the wrong
        # location cannot pass by copying another identical sentinel.
        words = [rng.getrandbits(32) & 0xbfffffff for _ in range(C.sizeof(EyeDataV2)//4)]
        frame = EyeDataV2.from_buffer_copy(struct.pack('<60I', *words))
        frame.no_user = case % 2
        frame.frame_sequence = rng.randint(-(1<<31), (1<<31)-1)
        frame.timestamp = rng.randint(-(1<<31), (1<<31)-1)
        frame.verbose.improvements.count = case % 11
        frame.verbose.combined.convergence_valid = (case//2) % 2
        for i, eye in enumerate((frame.verbose.left, frame.verbose.right)):
            eye.validity = (eye.validity & ~1) | ((case >> i) & 1)
        values=[rng.uniform(-1,2) for _ in range(30)]
        if case<3:values[0]=(-1,0,1)[case]
        values=struct.unpack('<30f',struct.pack('<30f',*values))
        result=EyeExpressionResult(frame.frame_sequence, frame.timestamp,
            bool(frame.verbose.left.validity & 1), bool(frame.verbose.right.validity & 1),
            (0,)*5, values)
        expected=project_expressions(result, frame, backend=backend)
        uc.mem_write(target,bytes(frame))
        uc.mem_write(stack+0x40,struct.pack('<30f',*values))
        uc.reg_write(UC_X86_REG_RSP,stack)
        uc.reg_write(UC_X86_REG_RDI,target)
        uc.emu_start(base+0x7f68,base+0x7fe3,timeout=100000,count=100)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x7fe3:
            raise AssertionError('SDK assignment block did not finish')
        if bytes(expected)!=bytes(uc.mem_read(target,C.sizeof(frame))):
            raise AssertionError(f'SDK projection differs in case {case}')
        uc.mem_write(legacy_target,bytes(frame)[:216])
        uc.mem_write(stack+0x38,struct.pack('<30f',*values))
        uc.reg_write(UC_X86_REG_RSP,stack)
        uc.reg_write(UC_X86_REG_RDI,legacy_target)
        uc.emu_start(base+0x7da7,base+0x7dce,timeout=100000,count=100)
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x7dce:
            raise AssertionError('SDK legacy assignment block did not finish')
        if bytes(expected)[:216]!=bytes(uc.mem_read(legacy_target,216)):
            raise AssertionError(f'SDK legacy projection differs in case {case}')
        # After the camera and predictor calls, the export updates the byte at
        # offset zero and the six-float buffer addressed through the third argument.
        pointer_slot, value_buffer = target+0x400, target+0x500
        uc.mem_write(legacy_target,bytes(frame)[:216])
        uc.mem_write(pointer_slot,struct.pack('<Q',value_buffer))
        uc.mem_write(value_buffer,b'\xa5'*32)
        uc.mem_write(stack+0x38,struct.pack('<6f',*values[:6]))
        uc.reg_write(UC_X86_REG_RSP,stack)
        uc.reg_write(UC_X86_REG_RSI,legacy_target)
        uc.reg_write(UC_X86_REG_R14,pointer_slot)
        uc.emu_start(base+0x9421,base+0x944f,timeout=100000,count=32)
        expected_legacy = bytes([values[0]>0]) + bytes(frame)[1:216]
        if (uc.reg_read(UC_X86_REG_RIP)!=base+0x944f
                or bytes(uc.mem_read(legacy_target,216))!=expected_legacy
                or bytes(uc.mem_read(value_buffer,32))!=struct.pack('<6f',*values[:6])+b'\xa5'*8):
            raise AssertionError(f'SDK image getter assignment differs in case {case}')
    return {'sdk_sha256':digest,'sdk_version':ARTIFACTS[digest],'runtime_msi_version':'1.3.1.1',
            'projection_backend':backend,'camera_only_polling':camera_only_poll(dll, digest),
            'method':'Isolated SDK field assignments and complete camera-only getters with a synthetic camera and stubbed imports',
            'cases':500,'origin_validity_combinations':4,'varied_measurements_and_padding':True,'all_240_frame_bytes_bit_exact':True,
            'image_getter_six_values_and_no_user_match':True,
            'legacy_prefix_bytes_match_v2':True,'device_calls_executed':False,
            'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll',type=Path)
    parser.add_argument('--backend', choices=('python','rust'), default='python')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.dll, backend=args.backend)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
