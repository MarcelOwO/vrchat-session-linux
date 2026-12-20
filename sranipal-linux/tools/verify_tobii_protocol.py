#!/usr/bin/env python3
"""Compare inner header/prefix decoding against the isolated service parser."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
from sranipal_linux.tobii_protocol import ServiceFramer

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_BLOCK
    from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong service artifact')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    context,source,stack,stop=0x20000000,0x20002000,0x30000000,0x40000000
    uc.mem_map(context,0x10000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    text=next(s for s in pe.sections if s.Name.rstrip(b'\0')==b'.text')
    def guard(uc,address,size,_):
        if not base+text.VirtualAddress<=address<base+text.VirtualAddress+text.Misc_VirtualSize:
            raise RuntimeError(f'Parser escaped original source text at {address:#x}')
    uc.hook_add(UC_HOOK_BLOCK,guard)
    rng=random.Random(0x418ca0)
    from sranipal_linux.tobii_commands import stream_subscribe,stream_unsubscribe,unit_information,feature_lock
    from sranipal_linux.eye_session import EYE_RUNTIME_FIELDS
    subscription_cases=0
    for case in range(101):
        for internal,stream_id in ((6,0x505),(12,0x508),(14,0x50b)):
            identity=rng.randrange(1,2**32)
            fields=(EYE_RUNTIME_FIELDS.get(stream_id,()) if case==100 else
                    tuple(rng.sample(range(1,34),rng.randrange(20))))
            uc.mem_write(context+0x4000,struct.pack('<'+'I'*len(fields),*fields) or b'\0')
            for address,command,args in (
                (0x410e00,stream_subscribe(identity,stream_id,fields=fields),
                 (identity,internal,context+0x4000,len(fields),context+0x6000,4096)),
                (0x410ee0,stream_unsubscribe(identity,stream_id),(identity,internal,context+0x6000,4096))):
                rsp=stack+0xff00
                uc.mem_write(rsp,struct.pack('<'+'I'*(len(args)+1),stop,*args))
                uc.reg_write(UC_X86_REG_ESP,rsp);uc.emu_start(address,stop,count=100000)
                size=uc.reg_read(UC_X86_REG_EAX)
                if uc.reg_read(UC_X86_REG_EIP)!=stop or size!=len(command.encode()):
                    raise AssertionError('Subscription builder did not finish correctly')
                if bytes(uc.mem_read(context+0x6000,size))!=command.encode():
                    raise AssertionError('Subscription command mismatch')
                subscription_cases+=1
    startup_cases=0
    for case in range(100):
        identity=rng.randrange(1,2**32)
        for address,command,args in (
            (0x40f910,unit_information(identity),(identity,context+0x6000,4096,0)),
            (0x40e520,feature_lock(identity),(identity,1001,context+0x6000,4096))):
            rsp=stack+0xff00
            uc.mem_write(rsp,struct.pack('<'+'I'*(len(args)+1),stop,*args))
            uc.reg_write(UC_X86_REG_ESP,rsp);uc.emu_start(address,stop,count=100000)
            size=uc.reg_read(UC_X86_REG_EAX)
            if uc.reg_read(UC_X86_REG_EIP)!=stop or size!=len(command.encode()) or bytes(uc.mem_read(context+0x6000,size))!=command.encode():
                raise AssertionError('Startup command differs')
            startup_cases+=1
    for case in range(500):
        values=(rng.choice((0x51,0x52,0x53)),rng.randrange(2**32),rng.randrange(2**32),
                rng.randrange(2**32),rng.randrange(2**32))
        body=rng.randbytes(rng.randrange(1,512)) if case%3 else b''
        payload=b'\0\0'+body if body else b''
        raw=struct.pack('>6I',*values,len(payload))+payload
        uc.mem_write(context,bytes(4096));uc.mem_write(source,raw)
        uc.mem_write(context+0xc,struct.pack('<I',1024))
        framer=ServiceFramer();translated=[];position=0
        # Exercise both implementations with the same fragmented stream.
        while position<len(raw):
            width=min(len(raw)-position,rng.randrange(1,40))
            chunk=raw[position:position+width]
            uc.mem_write(context+4,struct.pack('<I',width))
            uc.mem_write(context+0x10,struct.pack('<I',source+position))
            rsp=stack+0xff00
            uc.mem_write(rsp,struct.pack('<II',stop,context));uc.reg_write(UC_X86_REG_ESP,rsp)
            uc.emu_start(0x418ca0,stop,count=100000)
            if uc.reg_read(UC_X86_REG_EIP)!=stop:raise AssertionError('Parser did not finish')
            translated+=framer.feed(chunk);position+=width
        if uc.reg_read(UC_X86_REG_EAX)!=1 or len(translated)!=1:raise AssertionError('Incomplete message')
        original=struct.unpack('<5I',uc.mem_read(context+0x448,20))
        message=translated[0]
        if original!=(message.message_type,message.message_id,message.channel,message.opcode,message.status):
            raise AssertionError('Header mismatch')
        if payload:
            remaining,_,offset,pointer=struct.unpack('<4I',uc.mem_read(context+0x438,16))
            original_body=bytes(uc.mem_read(pointer+offset,remaining))
        else:original_body=b''
        if original_body!=message.payload:raise AssertionError('Body mismatch')
        framer.finish()
    return {'service_sha256':EXPECTED,'fragmented_message_cases':500,
            'subscription_command_cases':subscription_cases,'all_subscription_bytes_match':True,
            'runtime_field_selection_commands_match':True,
            'startup_command_cases':startup_cases,'all_startup_command_bytes_match':True,
            'all_header_fields_and_payloads_match':True,'device_commands_transmitted':False,
            'scope':'Inner service parser only; USB outer envelope and live transport unverified'}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable',type=Path);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();result=verify(args.executable)
    args.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
