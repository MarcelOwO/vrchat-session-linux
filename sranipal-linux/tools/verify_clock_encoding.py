#!/usr/bin/env python3
"""Compare clock splitting/joining to isolated supplied DLL instructions."""
import argparse,hashlib,json,random,struct
from pathlib import Path
from sranipal_linux.clock_encoding import encode_clock_words,decode_clock_words
CAMERA='ccc0ab234dbc044cc125473aa28eeec95d610101e206182b4c2eb5b8000875a7'
SDK='58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e'
ENGINE='480be64f6c8837efbe3f302db336de64d51f8084c280af96d7e509dd2911bfc9'
def verify(camera,sdk,engine):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_64
    from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RBX,UC_X86_REG_RIP,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8,UC_X86_REG_RAX
    u=Uc(UC_ARCH_X86,UC_MODE_64);base=0x180000000
    # Each artifact has the same preferred image base; load them in turn.
    def load(path,digest):
        data=Path(path).read_bytes()
        if hashlib.sha256(data).hexdigest()!=digest:raise ValueError('Unexpected source artifact')
        p=pefile.PE(data=data);return p.get_memory_mapped_image()
    cam=load(camera,CAMERA);lib=load(sdk,SDK)
    size=(max(len(cam),len(lib))+4095)&~4095
    u.mem_map(base,size);u.mem_map(0x20000000,0x10000)
    stack=0x20008000;target=0x20004000
    rng=random.Random(0xa5c2)
    values=[0,1,(1<<20)-1,1<<20,(1<<40)-1,1<<40,-1,-(1<<63),(1<<63)-1]
    values += [rng.randrange(-(1<<63),1<<63) for _ in range(1000)]
    for value in values:
        u.mem_write(base,cam);u.mem_write(stack,bytes(256))
        for off,val in ((0x20,0xfffff),(0x34,0),(0x38,20),(0x3c,1)):
            u.mem_write(stack+off,struct.pack('<I',val))
        u.mem_write(stack+0x40,struct.pack('<q',value));u.mem_write(stack+0x68,struct.pack('<Q',target))
        u.reg_write(UC_X86_REG_RSP,stack)
        u.emu_start(base+0xa5c2,base+0xa601,count=100)
        words=struct.unpack('<II',u.mem_read(target,8))
        if words!=encode_clock_words(value):raise AssertionError('Clock split differs')
        u.mem_write(base,lib);u.mem_write(stack+0x38,struct.pack('<II',*words))
        u.reg_write(UC_X86_REG_RSP,stack);u.reg_write(UC_X86_REG_RBX,target+16)
        u.emu_start(base+0x8f1c,base+0x8f30,count=100)
        actual=struct.unpack('<Q',u.mem_read(target+16,8))[0]
        if actual!=decode_clock_words(*words):raise AssertionError('Clock join differs')
    engine_image=load(engine,ENGINE)
    v=Uc(UC_ARCH_X86,UC_MODE_64);v.mem_map(base,(len(engine_image)+4095)&~4095)
    v.mem_write(base,engine_image);v.mem_map(0x20000000,0x10000);v.mem_map(0x30000000,0x1000)
    for _ in range(1000):
        counter=rng.randrange(0,10**14);frequency=rng.randrange(1000,10**9)
        rsp=0x20008008;v.mem_write(rsp,struct.pack('<Q',0x30000000))
        v.reg_write(UC_X86_REG_RSP,rsp);v.reg_write(UC_X86_REG_RCX,counter)
        v.reg_write(UC_X86_REG_RDX,1000000);v.reg_write(UC_X86_REG_R8,frequency)
        v.emu_start(base+0x395a0,0x30000000,count=10000)
        if v.reg_read(UC_X86_REG_RIP)!=0x30000000 or v.reg_read(UC_X86_REG_RAX)!=counter*1000000//frequency:
            raise AssertionError('Performance counter scaling differs')
    return {'camera_sha256':CAMERA,'sdk_sha256':SDK,'cases':len(values),
            'engine_sha256':ENGINE,'performance_counter_scaling_cases':1000,
            'counter_scale':'integer microseconds',
            'all_clock_words_and_reconstructed_values_match':True,
            'scope':'isolated arithmetic; Windows QPC source is statically identified, Linux/device epoch correspondence and hardware remain unverified'}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('camera',type=Path);p.add_argument('sdk',type=Path);p.add_argument('engine',type=Path);p.add_argument('--output',required=True,type=Path)
    a=p.parse_args();out=verify(a.camera,a.sdk,a.engine);a.output.write_text(json.dumps(out,indent=2)+'\n');print(json.dumps(out,indent=2))
