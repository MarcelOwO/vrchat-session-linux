#!/usr/bin/env python3
"""Verify source limited-image stream selector and its wire-ID mapping."""
import argparse,hashlib,json,struct
from pathlib import Path
EXPECTED='480be64f6c8837efbe3f302db336de64d51f8084c280af96d7e509dd2911bfc9'
def verify(path):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
    from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RCX,UC_X86_REG_RAX,UC_X86_REG_RIP
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Wrong stream-engine artifact')
    pe=pefile.PE(data=data);base=pe.OPTIONAL_HEADER.ImageBase
    # Limited-image subscription passes internal stream selector 11 to the
    # request routine; check the whole source call site against the pinned DLL.
    code=bytes.fromhex('488b8ff8050000ba0b000000e81b3fecff')
    if pe.get_data(0x14adc4,len(code))!=code:raise AssertionError('Subscription call changed')
    u=Uc(UC_ARCH_X86,UC_MODE_64);u.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    u.mem_write(base,pe.get_memory_mapped_image());u.mem_map(0x20000000,0x1000);u.mem_map(0x30000000,0x1000)
    mapping={}
    for selector in range(1,12):
        u.mem_write(0x20000800,struct.pack('<Q',0x30000000))
        u.reg_write(UC_X86_REG_RSP,0x20000800);u.reg_write(UC_X86_REG_RCX,selector)
        u.emu_start(base+0x181a80,0x30000000,count=100)
        if u.reg_read(UC_X86_REG_RIP)!=0x30000000:raise AssertionError('Selector did not return')
        mapping[str(selector)]=u.reg_read(UC_X86_REG_RAX)
    if mapping['11']!=0x508:raise AssertionError('Limited-image selector mismatch')
    return {'engine_sha256':EXPECTED,'limited_image_internal_selector':11,'wire_stream_id':mapping['11'],
            'selector_mapping':mapping,'scope':'static call-site plus isolated selector instructions; event layout and hardware unverified'}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('engine',type=Path);p.add_argument('--output',required=True,type=Path)
    a=p.parse_args();out=verify(a.engine);a.output.write_text(json.dumps(out,indent=2)+'\n');print(json.dumps(out,indent=2))
