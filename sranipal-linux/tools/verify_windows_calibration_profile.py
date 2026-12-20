#!/usr/bin/env python3
"""Verify Windows profile payload extraction against original instructions."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EAX
from sranipal_linux.calibration_results import MAX_BLOB_BYTES
from sranipal_linux.windows_calibration_profile import WindowsCalibrationProfile

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path, *, backend='python'):
    if backend == 'rust':
        from sranipal_linux.rust_calibration_profile import decode_windows as decode
    elif backend == 'python':
        decode = WindowsCalibrationProfile.decode
    else:
        raise ValueError('Select the python or rust backend')
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected platform service')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;image=pe.get_memory_mapped_image()
    if struct.unpack_from('<III',image,0x7b8464-base)!=(0x6da5e4,0x632120,0x6321e0):
        raise AssertionError('Unexpected profile codec registration')
    if image[0x6da5e4-base:0x6da5e4-base+18]!=b'calibration.setpm\0':
        raise AssertionError('Unexpected profile filename')
    for va,expected in ((0x631ac8,'8b45003d00001000'),
                        (0x631b0a,'8b033d00000001'),
                        (0x631b43,'8b0383c008034500'),
                        (0x631b62,'0fb6003b01'),(0x631b7e,'8b41f853ffd0')):
        data=bytes.fromhex(expected)
        if image[va-base:va-base+len(data)]!=data:raise AssertionError(f'File loader changed at {va:#x}')
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(len(image)+4095)&~4095);uc.mem_write(base,image)
    data,stack,stop=0x20000000,0x30000000,0x40000000
    # Keep the input and copied output disjoint for maximum-size valid profiles.
    heap = 0x50000000
    span = ((MAX_BLOB_BYTES + 4 + 4095) // 4096) * 4096
    uc.mem_map(data,0x1000+span);uc.mem_map(heap,span)
    uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    uc.mem_write(0x5d9011,b'\xc3');uc.mem_write(0x5d2610,b'\xc3')
    def hook(machine,address,size,user):
        sp=machine.reg_read(UC_X86_REG_ESP)
        if address==0x5d9011:machine.reg_write(UC_X86_REG_EAX,heap)
        elif address==0x5d2610:
            dst,src,length=struct.unpack('<III',machine.mem_read(sp+4,12))
            machine.mem_write(dst,bytes(machine.mem_read(src,length)))
            machine.reg_write(UC_X86_REG_EAX,dst)
    uc.hook_add(UC_HOOK_CODE,hook,begin=0x5d2610,end=0x5d9011)
    rng=random.Random(0x6321e0)
    cases = [(rng.randrange(2**32), rng.randbytes(rng.randrange(1,1025))) for _ in range(103)]
    if backend == 'rust':
        cases.extend((ident, rng.randbytes(length)) for ident, length in
                     ((0, 1), (0x7fffffff, 1024), (0x80000000, 65536), (0xffffffff, MAX_BLOB_BYTES)))
    for i, (ident, body) in enumerate(cases):
        payload=struct.pack('<I',ident)+body
        raw=struct.pack('<I',1)+b'\x01'+struct.pack('<I',len(payload))+payload
        result=decode(raw,device_identity='source-test')
        uc.mem_write(data,struct.pack('<II',len(payload),data+0x1000))
        uc.mem_write(data+0x1000,payload);uc.mem_write(data+0x100,bytes(16))
        sp=stack+0xff00;uc.mem_write(sp,struct.pack('<III',stop,data,data+0x100));uc.reg_write(UC_X86_REG_ESP,sp)
        uc.emu_start(0x6321e0,stop,count=10000)
        length,pointer,source_id=struct.unpack('<III',uc.mem_read(data+0x104,12))
        if uc.reg_read(UC_X86_REG_EAX)&0xff!=1 or (length,source_id)!=(len(body),result.profile_id):
            raise AssertionError(f'Profile header mismatch at case {i}')
        if bytes(uc.mem_read(pointer,length))!=result.archive.blob:raise AssertionError('Profile blob mismatch')
    return {'service_sha256':EXPECTED,'registered_filename':'calibration.setpm',
            'serialize_va':'0x632120','deserialize_va':'0x6321e0',
            'source_payload_cases':len(cases),'all_ids_and_blobs_match':True,
            'outer_file_framing':'static inspection of 0x631960',
            'device_serial_in_file_verified':False,'hardware_verified':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service');p.add_argument('--output',required=True)
    p.add_argument('--backend', choices=('python', 'rust'), default='python')
    args=p.parse_args();result=verify(args.service, backend=args.backend)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
