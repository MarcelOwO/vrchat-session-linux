#!/usr/bin/env python3
"""Replay the two shipped camera Process routines with a synthetic staged mailbox."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
from types import SimpleNamespace

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_HOOK_CODE, UC_MODE_64
from unicorn.x86_const import (UC_X86_REG_R8, UC_X86_REG_RAX, UC_X86_REG_RCX,
                               UC_X86_REG_RDX, UC_X86_REG_RIP, UC_X86_REG_RSP,
                               UC_X86_REG_XMM0)

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.frames import Verbose
from sranipal_linux.limited_image_conversion import LimitedImage, LimitedPair
from sranipal_linux.gaze_filter import GazeSmoother


MODULE_SHA = '0755f9261e8561e8aeccb53e40ce69443a6c31cd91a5bbf0f429c5a490ac6dc2'
DEVICE_SHA = 'ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'
ROOT = 0x20000000
STACK = 0x30000000
RETURN = 0x40000000


def load_image(uc, path, expected, base):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f'Unexpected build of {path}')
    with pefile.PE(data=raw) as image:
        uc.mem_map(base, (image.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
        uc.mem_write(base, image.get_memory_mapped_image(ImageBase=base))


def verify(module_path, device_path):
    # Both PEs prefer the same virtual address. Relocate the device image so
    # the real module vcall enters the actual Vive Eye device vtable.
    uc = Uc(UC_ARCH_X86, UC_MODE_64)
    module, device = 0x180000000, 0x190000000
    load_image(uc, module_path, MODULE_SHA, module)
    load_image(uc, device_path, DEVICE_SHA, device)
    uc.mem_map(ROOT, 0x10000)
    uc.mem_map(STACK, 0x20000)
    uc.mem_map(RETURN, 0x1000)

    def write(address, fmt, *values):
        uc.mem_write(address, struct.pack('<' + fmt, *values))

    def read(address, fmt):
        return struct.unpack('<' + fmt, uc.mem_read(address, struct.calcsize('<' + fmt)))

    instance, private, camera, config = [ROOT + offset for offset in (0, 0x100, 0x200, 0x300)]
    elements, banks = ROOT + 0x400, ROOT + 0x1000
    pixels, sequence, timestamp, verbose = ROOT + 0x3000, ROOT + 0x9000, ROOT + 0x9010, ROOT + 0x9100
    write(instance + 0x10, 'Q', private)
    write(private + 0x10, 'Q3H', camera, 200, 100, 1)
    write(camera, '2Q', device + 0x10bd0, config)
    write(config, '3H', 200, 100, 1)
    assert read(device + 0x10bd0 + 0x20, 'Q') == (device + 0xa190,)
    for i, output in enumerate((pixels, sequence, timestamp, verbose)):
        write(elements + i*24 + 16, 'Q', output)
    for i in range(6):
        write(private + 0x78 + i*8, 'Q', banks + i*3*88)

    clock_calls = []
    copied_from = []
    waits = []
    ticks = 0

    def trap(address, action):
        def on_entry(cpu, _address, _size, _data):
            action()
            sp = cpu.reg_read(UC_X86_REG_RSP)
            ret, = read(sp, 'Q')
            cpu.reg_write(UC_X86_REG_RSP, sp + 8)
            cpu.reg_write(UC_X86_REG_RIP, ret)
        uc.hook_add(UC_HOOK_CODE, on_entry, begin=address, end=address)

    def read_clock():
        clock_calls.append(ticks)
        uc.reg_write(UC_X86_REG_RAX, ticks)

    def concatenate():
        mats = []
        for reg in (UC_X86_REG_RCX, UC_X86_REG_RDX, UC_X86_REG_R8):
            mat, = read(uc.reg_read(reg) + 8, 'Q')
            rows, cols, data = read(mat + 8, 'iiQ')
            mats.append((rows, cols, data))
        (h, w, first), (h2, w2, second), (ho, wo, dest) = mats
        assert (h, w, h2, w2, ho, wo) == (100, 100, 100, 100, 100, 200)
        assert (first, second, dest) == (device + 0x19100, device + 0x19100 + 10000, pixels)
        copied_from.append((first, second))
        a, b = uc.mem_read(first, h*w), uc.mem_read(second, h*w)
        uc.mem_write(dest, b''.join(a[i:i+w] + b[i:i+w] for i in range(0, len(a), w)))

    def wait():
        # _Thrd_sleep receives an absolute timespec. With a stubbed epoch of
        # zero, the original conversion returns the requested duration.
        pointer = uc.reg_read(UC_X86_REG_RCX)
        waits.append(read(pointer, 'qi'))

    write(module + 0xd268, 'Q', RETURN + 0x100)
    write(device + 0x102f0, 'Q', RETURN + 0x200)
    trap(RETURN + 0x100, read_clock)
    trap(RETURN + 0x200, concatenate)
    trap(module + 0x1070, lambda: uc.reg_write(UC_X86_REG_XMM0, uc.reg_read(UC_X86_REG_XMM0) & ~(1 << 63)))
    write(device + 0x10198, 'Q', RETURN + 0x300)
    write(device + 0x10170, 'Q', RETURN + 0x400)
    trap(RETURN + 0x300, lambda: uc.reg_write(UC_X86_REG_RAX, 0))
    trap(RETURN + 0x400, wait)

    def process():
        sp = STACK + 0x1ff08
        write(sp, 'Q', RETURN)
        uc.reg_write(UC_X86_REG_RSP, sp)
        uc.reg_write(UC_X86_REG_RCX, instance)
        uc.reg_write(UC_X86_REG_RDX, 0)
        uc.reg_write(UC_X86_REG_R8, elements)
        uc.emu_start(module + 0x3c00, RETURN, count=200000)
        assert uc.reg_read(UC_X86_REG_RIP) == RETURN
        return uc.reg_read(UC_X86_REG_RAX) & 255

    rng = random.Random(0x3c00)
    successes = failures = 0
    for enabled in (False, True):
        smoother = GazeSmoother()
        # Record the fields supplied by the production runtime to the predictor.
        # Its input is already-decoded events, as are the original staged slots.
        session = SimpleNamespace(decode_limited_pair=lambda event: event.value,
                                  decode_timed_htc_sample=lambda event: event.value)
        publications = []
        def camera_fields(image, measurement, *, frame_sequence, timestamp_ms):
            return (image.tobytes(), struct.pack('<i', frame_sequence),
                    struct.pack('<I', timestamp_ms), measurement.verbose_bytes)
        runtime = EyeRuntime(session, pipeline=SimpleNamespace(process=camera_fields),
                             publisher=publications.append, gaze_smoother=smoother,
                             gaze_clock=lambda: ticks / 1000.)
        if enabled:
            runtime.set_gaze_sensitivity(.007)
        write(private + 0x28, 'B', int(enabled))
        uc.mem_write(banks, (struct.pack('<5d', 120., 1., .007, 1., -1.) + bytes(48)) * 18)
        planes = bytes(20000)
        uc.mem_write(device + 0x19100, planes)
        # Cross both logging-counter boundaries with no logging service attached.
        write(module + 0x11890, 'I', 499)
        write(device + 0x1f1b0, 'I', 299)
        for i in range(48):
            state = (0, 1, 2, 2, 2, 2)[i % 6]
            stopped = i % 7 == 1
            slot = i % 5
            ticks += (0, 7, 11, 8)[i % 4]
            if i and i % 8 == 0:
                planes = rng.randbytes(20000)
                uc.mem_write(device + 0x19100, planes)
                pair = LimitedPair(LimitedImage(0, i, ticks, planes[:10000]),
                                   LimitedImage(1, i + 1, ticks, planes[10000:]))
                previous_count = len(publications)
                assert runtime.consume(SimpleNamespace(message=SimpleNamespace(opcode=0x508), value=pair)) is None
                assert runtime.frames_published == len(publications) == previous_count
            sample = Verbose.from_buffer_copy(rng.randbytes(200))
            for eye in (sample.left, sample.right, sample.combined.eye):
                eye.validity = rng.randrange(32)
                for vector in (eye.origin_mm, eye.direction):
                    vector.x, vector.y, vector.z = [rng.uniform(-20., 20.) for _ in range(3)]
            number = ((i // 2) - 8) & 0xffffffff
            stamp = ((i // 3) - 10) & 0xffffffff
            write(device + 0x19068, 'IB', state, stopped)
            write(device + 0x190a4, 'I', slot)
            write(device + 0x190a8 + 4*slot, 'I', number)
            write(device + 0x19080 + 4*slot, 'I', stamp)
            uc.mem_write(device + 0x1ecc0 + 200*slot, bytes(sample))
            sizes = (20000, 4, 4, 200)
            address = (pixels, sequence, timestamp, verbose)
            sentinels = tuple(b'\xa5' * size for size in sizes)
            for ptr, original in zip(address, sentinels):
                uc.mem_write(ptr, original)
            before = bytes(uc.mem_read(banks, 18*88))
            success_count = read(module + 0x11890, 'I')[0]
            successful = state == 2 and not stopped
            assert process() == successful
            if successful:
                successes += 1
                assert bytes(uc.mem_read(banks, 18*88)) != before
                publications_before = len(publications)
                value = HtcCallbackSample(number, stamp, bytes(sample))
                observation = runtime.consume(SimpleNamespace(message=SimpleNamespace(opcode=0x505), value=value))
                assert len(publications) == publications_before + 1 and observation is publications[-1]
                expected = publications[-1]
                assert read(device + 0x19068, 'I') == (1,)
                assert read(module + 0x11890, 'I') == ((success_count+1)%501,)
            else:
                failures += 1
                expected = sentinels
                assert read(device + 0x19068, 'I') == (state,)
                assert bytes(uc.mem_read(banks, 18*88)) == before
                assert read(module + 0x11890,'I') == (success_count,)
            assert tuple(bytes(uc.mem_read(ptr,n)) for ptr,n in zip(address,sizes)) == expected
            assert len(clock_calls) == len(copied_from) == successes
            assert len(waits) == failures
    assert set(waits) == {(0, 1_000_000)}, set(waits)
    return {
        'module_sha256': MODULE_SHA, 'device_sha256': DEVICE_SHA,
        'rea_exports': ['ev_19e64da4621809912ce89387a4ada075b10ea4b281ed27e696b41b3bbcf9748a',
                        'ev_2164c19c2ef731eebfda28d327fb0eb1accbd7e80b63343fed2d6196f60484d2'],
        'module_process_rva':'0x3c00', 'device_process_rva':'0xa190', 'measurement_getter_rva':'0x7a40',
        'successful_measurements': successes, 'unsuccessful_polls': failures,
        'linux_comparison': 'EyeRuntime.consume through its default htc-buffer pairing, actual gaze filtering and predictor input boundary.',
        'outputs_checked':['20000 packed image bytes','32-bit source frame','32-bit source timestamp','200-byte VerboseData'],
        'success_checks':['Both bypassed and enabled filter banks advance on each successful call.',
                          'A fresh measurement uses the current image buffer, including its initial zeros and repeated contents.',
                          'Frame and timestamp pass through independently of the image and filter clock.',
                          'Only 18 gaze components can change after the device fills VerboseData.'],
        'failure_checks':['Stopped and empty/consumed mailbox polls leave all four output buffers and filter histories untouched.',
                          'A failed device poll requests a one-millisecond wait and returns false.'],
        'limits':['Serialized synthetic staged measurements and synthetic image callbacks represented by their buffer contents.',
                  'The imported OpenCV hconcat is modeled after checking its actual arguments. Clock, fabs, system-time and sleep calls are stubbed.',
                  'Windows thread scheduling, locking under actual concurrency, optical accuracy and physical capture timing remain unmeasured.'],
        'hardware_accessed':False,
    }


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('module',type=Path)
    cli.add_argument('device',type=Path)
    cli.add_argument('--output',type=Path,required=True)
    args = cli.parse_args()
    args.output.write_text(json.dumps(verify(args.module,args.device),indent=2)+'\n')
