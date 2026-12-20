"""Compare raw device error decoding and names with the installed Windows service."""
import argparse
import hashlib
import json
from pathlib import Path
import struct

import pefile
from unicorn import Uc, UC_ARCH_X86, UC_MODE_32
from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_EIP
from sranipal_linux.tobii_status import parser_error, wire_status_name

WIRE_CASES = (*range(0x20000400, 0x20000410), *range(0x200004ff, 0x20000518))
EXPECTED = '5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'


def wire_parser_result(machine, wire):
    # Enter immediately after the nonzero status is loaded, stop before logging.
    # A zero status takes the successful reply decoder at 0x414f10 instead.
    if wire == 0:
        return 0
    machine.reg_write(UC_X86_REG_EAX, wire)
    machine.emu_start(0x414fa0, 0x41504e, count=40)
    if machine.reg_read(UC_X86_REG_EIP) != 0x41504e:
        raise AssertionError('Wire status switch did not reach its return path')
    return machine.reg_read(UC_X86_REG_EAX)


def verify(path):
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != EXPECTED:
        raise ValueError('Unexpected platform service')
    pe = pefile.PE(data=blob)
    machine = Uc(UC_ARCH_X86, UC_MODE_32)
    base = pe.OPTIONAL_HEADER.ImageBase
    machine.mem_map(base, (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095)
    machine.mem_write(base, pe.get_memory_mapped_image())
    def word(address):
        return struct.unpack('<I', machine.mem_read(address, 4))[0]
    cases = (0, 1, 2, 9, 14, 17, 0x7fffffff, 0x80000000, 0xffffffff, *WIRE_CASES)
    for wire in cases:
        parser = wire_parser_result(machine, wire)
        entry = word(0x411110 + 4*parser)
        if machine.mem_read(entry, 1) != b'\xb8':
            raise AssertionError('Unexpected parser diagnostic name lookup')
        name = bytes(machine.mem_read(word(entry+1), 96)).split(b'\0', 1)[0].decode('ascii')
        if (parser, name) != (parser_error(wire), wire_status_name(wire)):
            raise AssertionError(f'Different result for {wire:#x}: {parser}, {name}')
    return dict(service_sha256=EXPECTED, checked_cases=len(cases), hardware_reported_wire='0x20000505',
                parser_result=parser_error(0x20000505), parser_name=wire_status_name(0x20000505),
                scope='Windows error switch and diagnostic name table. The tracker decides access to each stream.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(verify(args.service), indent=2) + '\n')
