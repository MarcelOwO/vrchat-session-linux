#!/usr/bin/env python3
"""Compare tracker-state field decoding with isolated original instructions."""
import argparse,hashlib,json,random,struct
from pathlib import Path
from sranipal_linux.tobii_protocol import ServiceMessage
from sranipal_linux.tracker_state import decode_tracker_state,tracker_runtime_record

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def field(identity,value):
    raw=value.encode('ascii')
    return (struct.pack('>BII',5,4,0x22710)+struct.pack('>BII',2,4,identity)+
            struct.pack('>BII',0x14,len(raw)+4,len(raw))+raw)

def verify(path):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
    from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX,UC_X86_REG_EBP,UC_X86_REG_ECX
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected service artifact')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
    memory=0x20000000;stack=0x30000000;stop=0x40000000
    uc.mem_map(memory,0x20000)
    for address in (stack,stop):uc.mem_map(address,0x10000)
    def numeric_environment(machine,address,size,user):
        if address not in (0x5d4f69,0x5dc4e2,0x5ddb61):return
        sp=machine.reg_read(UC_X86_REG_ESP);pop=0
        if address==0x5d4f69:
            machine.mem_write(machine.reg_read(UC_X86_REG_ECX),bytes(16));pop=4
        elif address==0x5dc4e2:
            char=struct.unpack('<I',machine.mem_read(sp+4,4))[0]
            machine.reg_write(UC_X86_REG_EAX,int(char in (9,10,11,12,13,32)))
        else:machine.reg_write(UC_X86_REG_EAX,memory+0x18000)
        machine.reg_write(UC_X86_REG_EIP,struct.unpack('<I',machine.mem_read(sp,4))[0]);machine.reg_write(UC_X86_REG_ESP,sp+4+pop)
    uc.hook_add(UC_HOOK_CODE,numeric_environment)
    rng=random.Random(1490)
    for i in range(200):
        identity=8 if i%2==0 else rng.randrange(8)
        value=rng.choice(('true','false')) if identity==8 else 'state'+str(rng.randrange(10000))
        body=field(identity,value);buf=memory+0x2000;out=memory+0x100
        uc.mem_write(buf,b'\0'+body+b'\0');uc.mem_write(memory,struct.pack('<6I',0,0,len(body),0,0,buf+1))
        rsp=stack+0xff00;uc.mem_write(rsp,struct.pack('<III',stop,memory,out));uc.reg_write(UC_X86_REG_ESP,rsp)
        uc.emu_start(0x41a740,stop,count=10000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX):raise AssertionError('Original field parser failed')
        observed,pointer=struct.unpack('<II',uc.mem_read(out,8))
        text=bytes(uc.mem_read(pointer,len(value)+1)).split(b'\0',1)[0].decode('ascii')
        result=decode_tracker_state(ServiceMessage(0x52,1,0,1490,0,body))
        if (observed,text)!=result.fields[0]:raise AssertionError('Tracker state field differs')
    # Full response parser selects schema by opcode and stores 124-byte records.
    context=memory;obj=memory+0x1000;records=memory+0x3000;payload=memory+0x10000
    full_fields=0
    for case in range(100):
        identities=rng.choices((0,1,2,3,5,6,7,8,99),k=rng.randrange(1,20))
        values=[(n,rng.choice(('true','false')) if n in (0,1,2,3,8) else rng.choice(('077','0xff','-1','4294967296','17tail')) if n==7 else 'state'+str(rng.randrange(10000))) for n in identities]
        body=b''.join(field(n,v) for n,v in values)
        uc.mem_write(context,bytes(0x1000));uc.mem_write(obj,bytes(0x100));uc.mem_write(records,bytes(0x6000))
        uc.mem_write(payload,b'\0'+body+b'\0')
        uc.mem_write(context+0x438,struct.pack('<I',len(body)))
        uc.mem_write(context+0x440,struct.pack('<II',0,payload+1))
        uc.mem_write(context+0x454,struct.pack('<I',1490))
        uc.mem_write(context+0x470,struct.pack('<II',records,0x6000))
        rsp=stack+0xff00;uc.mem_write(rsp,struct.pack('<III',stop,context,obj));uc.reg_write(UC_X86_REG_ESP,rsp)
        uc.emu_start(0x415a00,stop,timeout=1000000,count=500000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX):raise AssertionError('Original response parser failed')
        schema,_,count,pointer=struct.unpack('<4I',uc.mem_read(records,16))
        if schema!=21 or count!=len(values):raise AssertionError(f'Unexpected parsed record: {schema,count,len(values)}')
        original=[]
        for i in range(count):
            item=bytes(uc.mem_read(pointer+i*124,124));identity=struct.unpack_from('<I',item)[0]
            original.append((identity,item[4:].split(b'\0',1)[0].decode('ascii')))
        result=decode_tracker_state(ServiceMessage(0x52,1,0,1490,0,body))
        if tuple(original)!=result.fields:raise AssertionError('Full response fields differ')
        frame=stack+0x8000;owner=memory+0x800;output=memory+0x900
        canary=rng.randbytes(48);uc.mem_write(output,canary)
        uc.mem_write(owner+0x28,struct.pack('<I',records))
        uc.mem_write(frame-0x18,struct.pack('<I',owner));uc.mem_write(frame-0x10,bytes(4));uc.mem_write(frame+8,struct.pack('<I',output))
        uc.reg_write(UC_X86_REG_EBP,frame);uc.reg_write(UC_X86_REG_EAX,records)
        uc.emu_start(0x63e42d,0x63e5ba,count=10000)
        if uc.reg_read(UC_X86_REG_EIP)!=0x63e5ba:raise AssertionError('Boolean state conversion did not finish')
        if bytes(uc.mem_read(output,48))!=tracker_runtime_record(result,canary):raise AssertionError('State record differs')
        full_fields+=len(values)
    return {'service_sha256':EXPECTED,'original_field_parser':'0x41a740','field_cases':200,
            'all_fields_equal':True,'device_commands_transmitted':False,'hardware_verified':False,
            'full_response_parser':'0x415a00','full_response_cases':100,'full_response_fields':full_fields,
            'all_full_response_fields_equal':True,
            'boolean_record_cases':100,'repeated_field_ids_tested':True,
            'full_48_byte_state_record_cases':100,'numeric_locale_environment_mocked':True,
            'limitations':['Full response transaction and physical state freshness are not verified']}

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('executable',type=Path);p.add_argument('--output',type=Path,required=True)
    args=p.parse_args();result=verify(args.executable);args.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
