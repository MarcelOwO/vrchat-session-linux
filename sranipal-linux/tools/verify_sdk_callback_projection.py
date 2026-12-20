#!/usr/bin/env python3
"""Execute original eye callback cache updates and camera-triggered delivery.

Only the SDK's callback mapping instructions execute. Mutex operations and the
user callback are controlled memory-only stubs; no transport or device opens.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX, UC_X86_REG_RCX, UC_X86_REG_RIP, UC_X86_REG_RSP

SHA256 = '58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e'
MEMORY, END, LOCK, CALLBACK, VECTOR, STACK = (
    0x30000000, 0x30008000, 0x30008100, 0x30008200, 0x30009000, 0x3000f008)


def verify(path):
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != SHA256:
        raise ValueError('Expected the supplied installer SDK DLL')
    pe = pefile.PE(data=blob)
    base = pe.OPTIONAL_HEADER.ImageBase
    cases = []
    for version in (1, 2):
        cpu = Uc(UC_ARCH_X86, UC_MODE_64)
        cpu.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
        cpu.mem_write(base, pe.get_memory_mapped_image())
        cpu.mem_map(MEMORY, 0x20000)
        for offset in (0x10208, 0x10218):
            cpu.mem_write(base+offset, struct.pack('<Q', LOCK))
        cpu.mem_write(VECTOR, struct.pack('<Q', CALLBACK))
        for selected, offset in ((1, 0x16a40), (2, 0x16a28)):
            cpu.mem_write(base+offset, struct.pack('<QQ', VECTOR, VECTOR+(8 if selected == version else 0)))
        cpu.mem_write(base+0x16a02, b'\1')  # Prediction-enabled headset branch.
        delivered = []

        def stub(machine, address, size, _):
            if address == CALLBACK:
                output = machine.reg_read(UC_X86_REG_RCX)
                delivered.append(bytes(machine.mem_read(output, 216 if version == 1 else 240)))
            if address in (CALLBACK, LOCK):
                stack = machine.reg_read(UC_X86_REG_RSP)
                target, = struct.unpack('<Q', machine.mem_read(stack, 8))
                machine.reg_write(UC_X86_REG_RAX, 0)
                machine.reg_write(UC_X86_REG_RSP, stack+8)
                machine.reg_write(UC_X86_REG_RIP, target)

        for address in (CALLBACK, LOCK):
            cpu.hook_add(UC_HOOK_CODE, stub, begin=address, end=address)

        def run(rva, data):
            cpu.mem_write(MEMORY, data)
            cpu.mem_write(STACK, struct.pack('<Q', END))
            cpu.reg_write(UC_X86_REG_RSP, STACK)
            cpu.reg_write(UC_X86_REG_RCX, MEMORY)
            cpu.emu_start(base+rva, END, count=10000)
            assert cpu.reg_read(UC_X86_REG_RIP) == END

        prediction = [.9, .8, .25, .75]+[.1]*26
        count = 6 if version == 1 else 30
        predictor_rva = 0x8910 if version == 1 else 0x8930
        run(predictor_rva, struct.pack('<'+'f'*count, *prediction[:count]))
        assert not delivered  # Predictor events update cache, never user callbacks.
        for origin in (1., 2., 2.):
            camera = bytearray(20208)
            struct.pack_into('<ii', camera, 20000, 17, 42)
            struct.pack_into('<f', camera, 20008+8, origin)
            run(0x8550, bytes(camera))
        assert len(delivered) == 3
        prediction[2] = .5
        run(predictor_rva, struct.pack('<'+'f'*count, *prediction[:count]))
        assert len(delivered) == 3
        run(0x8550, bytes(camera))
        assert len(delivered) == 4
        sequences = [struct.unpack_from('<i', output, 4)[0] for output in delivered]
        timestamps = [struct.unpack_from('<i', output, 8)[0] for output in delivered]
        origins = [struct.unpack_from('<f', output, 24)[0] for output in delivered]
        openness = [struct.unpack_from('<f', output, 52)[0] for output in delivered]
        assert sequences == [17]*4 and timestamps == [42]*4
        assert origins == [1., 2., 2., 2.] and openness == [.25, .25, .25, .5]
        cases.append(dict(version=version, predictor_events=2, camera_events=4,
                          public_callbacks=len(delivered), sequences=sequences, timestamps=timestamps,
                          left_origin_x=origins, left_openness=openness,
                          identical_camera_events_both_delivered=delivered[1] == delivered[2]))
    return {
        'artifact_sha256': SHA256,
        'camera_callback_rva': '0x8550',
        'predictor_cache_callback_rvas': {'v1': '0x8910', 'v2': '0x8930'},
        'cases': cases,
        'conclusions': [
            'Camera events trigger public callbacks, using camera sequence, timestamp and verbose gaze.',
            'Predictor events only update cached weights; unchanged or absent new predictor events do not suppress camera callbacks.',
            'Repeated identical camera events and metadata still dispatch; sequence/time or output-byte deduplication is not the source contract.'],
        'substitutions': ['Mutex lock/unlock return success; the selected callback list contains one controlled user callback.',
                          'Camera and predictor payloads are synthetic; prediction-enabled branch is selected explicitly.'],
        'limitations': ['No original transport, thread scheduler, device, process or callback registration entrypoint executes.',
                        'Cross-stream ordering and concurrent callback races are not established.'],
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(verify(args.dll), indent=2)+'\n')
    print('Verified eight original camera callbacks and four predictor cache updates')
