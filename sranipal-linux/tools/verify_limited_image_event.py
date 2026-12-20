#!/usr/bin/env python3
"""Compare narrow image field parser against the original 32-bit parser."""
import argparse,hashlib,json,random,struct
from pathlib import Path
from sranipal_linux.limited_image_event import decode_limited_image_fields,ImageFieldList
from sranipal_linux.image_collection import image_collection_from_fields
EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'
def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
def u(value,tag=2):return typed(tag,struct.pack('>I',value))
def verify(path):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_BLOCK
    from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX,UC_X86_REG_ECX,UC_X86_REG_EDX,UC_X86_REG_EBP
    data=Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest()!=EXPECTED:raise ValueError('Wrong platform service')
    pe=pefile.PE(data=data);base=pe.OPTIONAL_HEADER.ImageBase
    for opcode in (0x508,0x50b):
        branch=struct.unpack('<I',pe.get_data(0x152b0+(opcode-0x500)*4,4))[0]
        if branch!=0x415194:raise AssertionError('Image dispatcher changed')
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    ctx,obj,buffer,payload,stack,stop=0x20000000,0x20001000,0x20002000,0x20010000,0x30000000,0x40000000
    uc.mem_map(ctx,0x20000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    section=next(s for s in pe.sections if s.Name.rstrip(b'\0')==b'.text')
    def guard(uc,address,size,_):
        if not base+section.VirtualAddress<=address<base+section.VirtualAddress+section.Misc_VirtualSize:
            raise RuntimeError(f'Parser escaped source text at {address:#x}')
    uc.hook_add(UC_HOOK_BLOCK,guard)
    rng=random.Random(0x508);count=0
    for case in range(100):
        ids=list(range(1,16))
        if case>=50:ids+=list(range(1,16))
        rng.shuffle(ids)
        packet=u((len(ids)<<16)|0xbb8,5)
        for identity in ids:
            packet+=u(0x20bb9,5)+u(identity)
            if identity==1:packet+=typed(6,struct.pack('>Q',rng.randrange(2**64)))
            elif identity in (8,14):
                list_size=rng.randrange(0,4)
                packet+=u(((list_size+1)<<16)|0x100,5)+u(rng.randrange(2**32))
                for _ in range(list_size):
                    packet+=u(0x932c8 if identity==8 else 0x42ee0,5)
                    if identity==8:
                        packet+=u(rng.randrange(2**32))
                        for _ in range(2):packet+=typed(3,struct.pack('>i',rng.randrange(-2**31,2**31)))
                        for _ in range(6):packet+=u(rng.randrange(2**32))
                    else:
                        for _ in range(3):packet+=u(rng.randrange(2**32))
                        packet+=typed(3,struct.pack('>i',rng.randrange(-2**31,2**31)))
            elif identity==15:
                blob=rng.randbytes(rng.randrange(1,2048));packet+=typed(0x15,struct.pack('>I',len(blob))+blob)
            else:packet+=u(rng.randrange(2**32))
        fields=decode_limited_image_fields(packet)
        uc.mem_write(ctx,bytes(0x1000));uc.mem_write(obj,bytes(0x100));uc.mem_write(buffer,bytes(0x6000));uc.mem_write(payload,packet)
        uc.mem_write(ctx+0x438,struct.pack('<I',len(packet)));uc.mem_write(ctx+0x440,struct.pack('<II',0,payload))
        uc.mem_write(ctx+0x470,struct.pack('<II',buffer,0x6000))
        rsp=stack+0xff00;uc.mem_write(rsp,struct.pack('<III',stop,ctx,obj));uc.reg_write(UC_X86_REG_ESP,rsp)
        uc.emu_start(0x414340,stop,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX):raise AssertionError('Original image parser failed')
        for index,field in enumerate(fields):
            entry=buffer+0x208+index*0x210
            if struct.unpack('<I',uc.mem_read(entry,4))[0]!=field.field_id:raise AssertionError('Field identity differs')
            if isinstance(field.value,ImageFieldList):
                length,pointer=struct.unpack('<II',uc.mem_read(entry+16,8))
                if length!=len(field.value.items):raise AssertionError('List length differs')
                if field.field_id==8:
                    expected=b''.join(struct.pack('<Iff6I',item.first,item.x,item.y,*item.remaining) for item in field.value.items)
                else:expected=b''.join(struct.pack('<3If',*item.values,item.intensity) for item in field.value.items)
                actual=bytes(uc.mem_read(pointer,len(expected))) if expected else b''
                if actual!=expected:raise AssertionError('Image list values differ')
                count+=1
                continue
            if isinstance(field.value,bytes):
                length,pointer=struct.unpack('<II',uc.mem_read(entry+16,8))
                actual=bytes(uc.mem_read(pointer,length))
            elif field.field_id==1:actual=struct.unpack('<Q',uc.mem_read(entry+16,8))[0]
            else:actual=struct.unpack('<I',uc.mem_read(entry+16,4))[0]
            if actual!=field.value:raise AssertionError(f'Field {field.field_id} differs')
            count+=1
        uc.reg_write(UC_X86_REG_ESP,rsp);uc.reg_write(UC_X86_REG_ECX,obj);uc.reg_write(UC_X86_REG_EDX,ctx)
        uc.emu_start(0x641ed0,0x642170,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=0x642170:raise AssertionError('Image converter did not reach boundary')
        converted=image_collection_from_fields(fields)
        original=bytes(uc.mem_read(uc.reg_read(UC_X86_REG_ESP)+0x18,0x5a8))
        if original!=converted.record:raise AssertionError('Image collection record differs')
        if bytes(uc.mem_read(uc.reg_read(UC_X86_REG_EBP),len(converted.blob)))!=converted.blob:
            raise AssertionError('Image collection blob differs')
    return {'service_sha256':EXPECTED,'source_parser':'0x414340','dispatch_opcodes':[1288,1291],
            'packets':100,'field_values_compared':count,'all_values_match':True,
            'duplicate_field_packets':50,
            'intermediate_record_cases':100,'all_intermediate_bytes_and_blobs_match':True,
            'scope':'all 15 known field types, including duplicated fields, on synthetic packets; image dimensions, side and hardware unverified'}
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service',type=Path);p.add_argument('--output',required=True,type=Path)
    a=p.parse_args();out=verify(a.service);a.output.write_text(json.dumps(out,indent=2)+'\n');print(json.dumps(out,indent=2))
