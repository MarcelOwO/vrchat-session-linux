#!/usr/bin/env python3
"""Check source identity and limited-image copy/concatenation instructions."""
import argparse,hashlib,json
from pathlib import Path
EXPECTED='ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'
def verify(path):
    import pefile
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Wrong camera module')
    pe=pefile.PE(data=data)
    checks={0x810a:'488b4c2460488bf8488b7120b910270000f3',
            0x8124:'480510270000488b4c2460488bf8488b7138b910270000f3',
            0xa246:'488d05b3ee000048894424204533c9448b4424348b542438488d8c2480010000e8e5cbffff',
            0xa275:'4898488d0d82ee00004803c8488bc148c74424280000000048894424204533c9448b4424348b542438488d8c2420010000e8a5cbffff',
            0xa30d:'488d942420010000488d4c2470e881caffff90488d942480010000488d4c2458e86ecaffff90',
            0xa333:'4c8d842488000000488d542470488d4c2458ff15a55f0000'}
    for address,hexbytes in checks.items():
        expected=bytes.fromhex(hexbytes)
        if pe.get_data(address,len(expected))!=expected:raise AssertionError(f'Instruction mismatch at {address:#x}')
    imports={item.address:item.name for library in pe.DIRECTORY_ENTRY_IMPORT for item in library.imports}
    if not (imports.get(0x1800102f0) or b'').startswith(b'?hconcat@cv@@'):
        raise AssertionError('Unexpected concatenation import')
    return {'camera_dll_sha256':EXPECTED,'first_pointer_offset':32,'second_pointer_offset':56,
            'bytes_copied_per_pointer':10000,'operation':'first buffer followed by second',
            'instruction_ranges_checked':list(map(hex,checks)),
            'scope':'static callback and process instruction checks; camera format, side semantics, timing and hardware unverified'}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();out=verify(a.dll);a.output.write_text(json.dumps(out,indent=2)+'\n');print(json.dumps(out,indent=2))
