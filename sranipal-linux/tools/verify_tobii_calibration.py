#!/usr/bin/env python3
"""Compare recovered calibration serializers with isolated service builders."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
from sranipal_linux.tobii_commands import calibration_start,calibration_stop,calibration_compute,calibration_point,calibration_clear,calibration_retrieve,calibration_apply,lens_configuration,tracker_state_query

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(executable):
    import pefile
    from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_PROT_READ,UC_PROT_WRITE,UC_PROT_EXEC,UC_HOOK_BLOCK
    from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EIP,UC_X86_REG_EAX,UC_X86_REG_MXCSR
    blob=Path(executable).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong service artifact')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_32)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095,UC_PROT_READ|UC_PROT_EXEC)
    uc.mem_write(base,pe.get_memory_mapped_image())
    output,stack,stop=0x20000000,0x30000000,0x40000000
    uc.mem_map(output,0x10000,UC_PROT_READ|UC_PROT_WRITE)
    uc.mem_map(stack,0x10000,UC_PROT_READ|UC_PROT_WRITE)
    uc.mem_map(stop,0x1000,UC_PROT_READ|UC_PROT_EXEC)
    text=next(s for s in pe.sections if s.Name.rstrip(b'\0')==b'.text')
    def guard(uc,address,size,_):
        if not base+text.VirtualAddress<=address<base+text.VirtualAddress+text.Misc_VirtualSize:
            raise RuntimeError(f'Command builder escaped source text at {address:#x}')
    uc.hook_add(UC_HOOK_BLOCK,guard)
    uc.reg_write(UC_X86_REG_MXCSR,0x1f80)
    rng=random.Random(1636)
    # Independently execute the service's opcode-to-response-schema lookup.
    response_schemas={}
    for opcode in (1010,1020,1030,1031,1032,1060,1070,1071,1080,1081,1100,1110,1470,1490):
        uc.mem_write(output,bytes(4096))
        rsp=stack+0xff00
        uc.mem_write(rsp,struct.pack('<III',stop,opcode,output))
        uc.reg_write(UC_X86_REG_ESP,rsp)
        uc.emu_start(0x410050,stop,count=10000)
        if uc.reg_read(UC_X86_REG_EIP)!=stop:raise AssertionError('Schema lookup did not finish')
        count=struct.unpack('<I',uc.mem_read(output,4))[0]
        schema=list(struct.unpack('<'+'I'*count,uc.mem_read(output+0x24,count*4)))
        expected=[1] if opcode in (1032,1071) else [13] if opcode==1100 else [21] if opcode==1490 else []
        if schema!=expected:raise AssertionError('Unexpected calibration response schema')
        response_schemas[str(opcode)]=schema
    # Exercise the primitive readers selected by those response schemas.
    from sranipal_linux.calibration import CalibrationReply
    from sranipal_linux.calibration_results import decode_calibration_result
    response_cases=0
    for iteration in range(100):
        for opcode,address in ((1071,0x419e00),(1032,0x419e00),(1100,0x419810)):
            value=rng.randrange(2**32) if opcode in (1032,1071) else rng.randbytes(rng.randrange(1,512))
            body=(b'\x02'+struct.pack('>II',4,value) if opcode in (1032,1071) else
                  b'\x15'+struct.pack('>II',len(value)+4,len(value))+value)
            uc.mem_write(output,bytes(4096))
            uc.mem_write(output+0x2000,body)
            # Primitive reader cursor: remaining +8, offset +16, buffer +20.
            uc.mem_write(output,struct.pack('<6I',0,0,len(body),0,0,output+0x2000))
            rsp=stack+0xff00
            uc.mem_write(rsp,struct.pack('<IIII',stop,output,output+0x100,output+0x104))
            uc.reg_write(UC_X86_REG_ESP,rsp)
            uc.emu_start(address,stop,count=10000)
            if uc.reg_read(UC_X86_REG_EIP)!=stop or uc.reg_read(UC_X86_REG_EAX):
                raise AssertionError('Response reader failed')
            if opcode in (1032,1071):
                original=struct.unpack('<I',uc.mem_read(output+0x100,4))[0]
                translated=decode_calibration_result(CalibrationReply(1,opcode,0,body)).per_eye_result
            else:
                pointer,length=struct.unpack('<II',uc.mem_read(output+0x100,8))
                original=bytes(uc.mem_read(pointer,length))
                translated=decode_calibration_result(CalibrationReply(1,opcode,0,body)).blob
            if original!=translated:raise AssertionError('Response payload differs')
            response_cases+=1
    count=0
    for iteration in range(100):
        identity=rng.randrange(1,2**32)
        tests=[(0x40ee30,calibration_start(identity),()),
               (0x40ef00,calibration_stop(identity),()),
               (0x40ead0,calibration_compute(identity),()),
               (0x40eaf0,calibration_compute(identity,per_eye_results=True),())]
        tests.extend(((0x40eb10,calibration_clear(identity),()),
                      (0x40eb30,calibration_retrieve(identity),()),
                      (0x40f8f0,tracker_state_query(identity),())))
        blob=rng.randbytes(rng.randrange(1,512))
        uc.mem_write(output+0x4000,blob)
        tests.append((0x40ed70,calibration_apply(identity,blob),(output+0x4000,len(blob))))
        vectors=tuple(rng.uniform(-1000,1000) for _ in range(6))
        uc.mem_write(output+0x8000,struct.pack('<6f',*vectors))
        tests.append((0x40fa50,lens_configuration(identity,vectors[:3],vectors[3:]),(output+0x8000,output+0x800c)))
        for dimension in (2,3):
            point=tuple(rng.uniform(-1000,1000) for _ in range(dimension))
            for discard in (False,True):
                eyes=rng.choice((1,2,3))
                rva={(2,False):0x40e7b0,(3,False):0x40e8b0,
                     (2,True):0x40eb50,(3,True):0x40ec50}[dimension,discard]
                args=tuple(struct.unpack('<I',struct.pack('<f',v))[0] for v in point)+(eyes,)
                tests.append((rva,calibration_point(identity,point,discard=discard,eyes=eyes),args))
                if dimension == 2 and not discard:
                    tests.append((0x40e9d0,calibration_point(identity,point,eyes=eyes,per_eye_results=True),args))
        for address,command,args in tests:
            rsp=stack+0xff00
            uc.mem_write(output,bytes([0x5a])*0x1000)
            values=(stop,identity,*args,output,0x1000)+((0,) if address in (0x40eb30,0x40f8f0) else ())
            uc.mem_write(rsp,struct.pack('<'+'I'*len(values),*values))
            uc.reg_write(UC_X86_REG_ESP,rsp)
            uc.emu_start(address,stop,timeout=1_000_000,count=500000)
            if uc.reg_read(UC_X86_REG_EIP)!=stop:raise AssertionError('Original command did not finish')
            length=uc.reg_read(UC_X86_REG_EAX)
            expected=command.encode()
            if length!=len(expected) or bytes(uc.mem_read(output,length))!=expected:
                raise AssertionError(f'Calibration request differs at {address:#x}, iteration {iteration}')
            count+=1
    return {'service_sha256':EXPECTED,'commands':count,'all_request_bytes_bit_exact':True,
            'response_schema_types':response_schemas,'response_payload_cases':response_cases,
            'all_response_values_bit_exact':True,
            'operations':['start','stop','compute','compute_per_eye','collect_2d_per_eye','collect_2d','collect_3d','discard_2d','discard_3d','clear','retrieve','apply','set_lens_configuration','tracker_state_query'],
            'device_commands_transmitted':False,'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('executable',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    result=verify(args.executable)
    args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
