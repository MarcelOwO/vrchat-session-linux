#!/usr/bin/env python3
"""Check source identity, ROI constants and concatenation call in camera DLL."""
import argparse,hashlib,json,struct
from pathlib import Path
EXPECTED='9e1d914a674955df42c99ff4e99e92b7f715edee7a2f3b8db72729f0b4265b77'
def verify(path):
    import pefile
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Wrong camera module')
    pe=pefile.PE(data=data)
    left=struct.unpack('<4i',pe.get_data(0x8ca0,16))
    right=struct.unpack('<4i',pe.get_data(0x8cb0,16))
    if left!=(0,0,400,400) or right!=(400,0,400,400):raise AssertionError('Unexpected ROI constants')
    expected=bytes.fromhex('660f6f05f4560000f30f7f45a04c8d45a0')
    if pe.get_data(0x35b4,len(expected))!=expected:raise AssertionError('First ROI load differs')
    if pe.get_data(0x35d6,17)!=bytes.fromhex('660f6f05c2560000f30f7f45b04c8d45b0'):
        raise AssertionError('Second ROI load differs')
    imports={item.address:item.name for library in pe.DIRECTORY_ENTRY_IMPORT for item in library.imports}
    if not (imports.get(0x180008318) or b'').startswith(b'?hconcat@cv@@'):
        raise AssertionError('Unexpected concatenation import')
    if pe.get_data(0x365c,6)!=bytes.fromhex('ff15b64c0000'):
        raise AssertionError('Unexpected concatenation call')
    if pe.get_data(0x8530,16)!=bytes.fromhex('5955593200001000800000aa00389b71'):
        raise AssertionError('Unexpected YUY2 media subtype')
    if pe.get_data(0x170a,14)!=bytes.fromhex('c7403490010000c7403890010000'):
        raise AssertionError('Unexpected capture dimensions')
    # SampleCB copies to the same allocation from which the reader copies.
    if struct.unpack('<Q', pe.get_data(0x8ab0 + 3*8, 8))[0] != 0x180006400:
        raise AssertionError('Unexpected sample callback')
    capture_path = {
        0x13df: '48c7417800e20400b900e20400e8d357000048894770', # allocate 320000 bytes
        0x152f: '488b4f70488d0576750000488902488d05ac0300004889420848894a10', # bind destination to callback
        0x6473: '488b06488bceff50584c8b45108bc8488b542458ff5508', # pass sample length and pointer
        0x18f0: '4d8bc84c8bc28bd1e963ffffff', # reorder arguments
        0x1881: '488d0df8af0000ff155a680000', # producer lock
        0x189a: '4c8bc6488bd7488bcbe8fe600000', # copy to shared destination
        0x18a9: '488d0d80af0000ff1552680000', # wake reader
        0x1b1e: '488d2d5bad0000', # reader mutex
        0x1bac: '488d0d7dac0000ff151f650000', # timed wait
        0x1bd6: '4c8b4778488b5770488bcee8c05d0000', # read from same destination
        0x79a6: 'ff25d4070000', # memcpy thunk
    }
    for rva, encoded in capture_path.items():
        expected = bytes.fromhex(encoded)
        if pe.get_data(rva, len(expected)) != expected:
            raise AssertionError(f'Unexpected camera handoff at RVA {rva:#x}')
    for rva, name in ((0x8180,b'memcpy'), (0x80e8,b'_Mtx_lock'), (0x8108,b'_Cnd_broadcast'), (0x80d8,b'_Cnd_timedwait')):
        if imports.get(0x180000000+rva) != name:
            raise AssertionError(f'Unexpected camera handoff import at RVA {rva:#x}')
    return {'camera_dll_sha256':EXPECTED,'left_roi':left,'right_roi':right,
            'source':'VA35b4 loads right ROI first; VA35d6 loads left; VA365c calls cv::hconcat',
            'requested_windows_media_subtype':'YUY2','requested_dimensions':[400,400],
            'capture_handoff':{'bytes':320000,'sample_callback_rva':'0x6400','write_rva':'0x18a3',
                               'read_rva':'0x1be1','storage':'one shared image overwritten by the sample callback'},
            'hardware_verified':False,'scope':'Static identity and instruction checks; not negotiated camera format or device behavior'}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',type=Path);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=verify(a.dll);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
