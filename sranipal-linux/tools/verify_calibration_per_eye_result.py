#!/usr/bin/env python3
"""Compare the 1071 result mapping with isolated platform-service instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_EBP

from sranipal_linux.calibration_results import CalibrationResult

EXPECTED = '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'


def verify(path):
    blob = Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest() != EXPECTED:
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=blob)
    image, base = pe.get_memory_mapped_image(), pe.OPTIONAL_HEADER.ImageBase
    # This check ties the mapping to the service operation's protocol gate.
    if image[0x63b76e-base:0x63b778-base] != bytes.fromhex('81bfc401000008000100'):
        raise AssertionError('Unexpected protocol-version comparison')
    uc = Uc(UC_ARCH_X86, UC_MODE_32)
    uc.mem_map(base, (len(image)+4095) & ~4095)
    uc.mem_write(base, image)
    data, frame = 0x10000000, 0x10010000
    uc.mem_map(data, 0x1000)
    uc.mem_map(frame, 0x1000)
    uc.mem_write(frame+8, struct.pack('<I', data+0x200))
    values = [0, 1, 2, 3, 4, 0x7fffffff, 0x80000000, 0xffffffff]
    rng = random.Random(1071)
    values.extend(rng.getrandbits(32) for _ in range(1000))
    for value in values:
        uc.mem_write(data+8, struct.pack('<I', value))
        uc.mem_write(data+0x200, b'\xff'*4)
        uc.reg_write(UC_X86_REG_EAX, data)
        uc.reg_write(UC_X86_REG_EBP, frame)
        uc.emu_start(0x63b8a8, 0x63b944, count=32)
        expected = struct.unpack('<I', uc.mem_read(data+0x200, 4))[0]
        actual = CalibrationResult(0, per_eye_result=value).platform_per_eye_result
        if actual != expected:
            raise AssertionError(f'{value=:#x} {expected=} {actual=}')
    return {'service_sha256': EXPECTED, 'rea_evidence_id': 'ev_1003a39da05447073a861a641412e627119513662d74847fefa64c7b04a20531',
            'mapping_instruction_range': ['0x63b8a8', '0x63b8dd'],
            'protocol_gate_checked_statically': '0x10008', 'tested_values': len(values),
            'meaning_of_values': 'unknown', 'hardware_verified': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    result = verify(args.service)
    Path(args.output).write_text(json.dumps(result, indent=2)+'\n')
    print(json.dumps(result, indent=2))
