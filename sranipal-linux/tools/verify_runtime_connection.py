#!/usr/bin/env python3
"""Compare SDK context creation policy with isolated original instructions."""
import argparse,hashlib,json,random,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RSP,UC_X86_REG_RIP,UC_X86_REG_RAX,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8,UC_X86_REG_R9
from sranipal_linux.runtime_connection import RuntimeConnection,context_info_from_pointer
from sranipal_linux.runtime_protocol import RuntimeRequestHeader,RuntimeRequestIds

SDK_HASHES={'58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e',
            'ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7'}
CLIENT_HASH='68bd2d936f6ea29d6202ff7149bdb9dc73512295dd00fb9df8b10df8d750a69a'

def load(path,expected):
    raw=Path(path).read_bytes();digest=hashlib.sha256(raw).hexdigest()
    if digest not in expected:raise ValueError('Unexpected original binary')
    pe=pefile.PE(data=raw);base=pe.OPTIONAL_HEADER.ImageBase
    uc=Uc(UC_ARCH_X86,UC_MODE_64)
    uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095)
    uc.mem_write(base,pe.get_memory_mapped_image())
    for address in (0x20000000,0x30000000):uc.mem_map(address,0x10000)
    return pe,uc,base,digest

def execute(uc,address):
    stack,stop=0x20008000,0x30000000
    uc.mem_write(stack,struct.pack('<Q',stop));uc.reg_write(UC_X86_REG_RSP,stack)
    uc.emu_start(address,stop,count=1000)
    if uc.reg_read(UC_X86_REG_RIP)!=stop:raise AssertionError('Original function did not return')
    return struct.unpack('<i',struct.pack('<I',uc.reg_read(UC_X86_REG_RAX)&0xffffffff))[0]

def verify(paths,client_path):
    rng=random.Random(9290);reports=[]
    for path in paths:
        pe,uc,base,digest=load(path,SDK_HASHES)
        exports={item.name:item.address for item in pe.DIRECTORY_ENTRY_EXPORT.symbols}
        entry=base+exports[b'CreateRuntimeConnection']
        if entry!=base+0x92f0:raise AssertionError('Unexpected SDK export entry')
        imports={item.name:item.address for dll in pe.DIRECTORY_ENTRY_IMPORT for item in dll.imports}
        query_stub,create_stub=0x30001000,0x30002000
        uc.mem_write(imports[b'ViveSR_GetContextInfo'],struct.pack('<Q',query_stub))
        uc.mem_write(imports[b'ViveSR_CreateContext'],struct.pack('<Q',create_stub))
        observed=[];state={}
        def hook(machine,address,size,user):
            if address not in (query_stub,create_stub):return
            if address==query_stub:
                if machine.reg_read(UC_X86_REG_RCX)!=0:raise AssertionError('Unexpected context query kind')
                observed.append(('query',0));result=state['query']
            else:
                name=machine.reg_read(UC_X86_REG_RCX);option=machine.reg_read(UC_X86_REG_RDX)
                if bytes(machine.mem_read(name,2))!=b'\0\0' or option!=0:raise AssertionError('Unexpected create arguments')
                observed.append(('create','',0));result=state['create']
            sp=machine.reg_read(UC_X86_REG_RSP)
            machine.reg_write(UC_X86_REG_RAX,result&0xffffffff)
            machine.reg_write(UC_X86_REG_RIP,struct.unpack('<Q',machine.mem_read(sp,8))[0])
            machine.reg_write(UC_X86_REG_RSP,sp+8)
        uc.hook_add(UC_HOOK_CODE,hook)
        class Backend:
            def get_context_info(self,kind):calls.append(('query',kind));return state['query']
            def create_context(self,name,option):calls.append(('create',name,option));return state['create']
        model=RuntimeConnection(Backend());cases=0
        for index in range(1200):
            if index%20==0:
                model=RuntimeConnection(Backend());uc.mem_write(base+0x16a01,b'\0')
            state.update(query=rng.choice((0,0,-1,1,-2,1001,0xffffffff)),
                         create=rng.choice((0,0,-1,-2,1,1001,0x80000000,rng.getrandbits(32))))
            calls=[];observed.clear()
            original=execute(uc,entry);actual=model.connect()
            if (original,bytes(uc.mem_read(base+0x16a01,1)),observed)!=(actual,bytes((model.created,)),calls):
                raise AssertionError(f'Context branch mismatch: {index=}, {state=}')
            cases+=1
        reports.append({'sha256':digest,'entry':hex(entry),'cases':cases})
    pe,uc,base,client_digest=load(client_path,{CLIENT_HASH})
    values=[0,1,2,0x7fffffffffffffff,0x8000000000000000,0xffffffffffffffff]
    values.extend(rng.getrandbits(64) for _ in range(1000))
    for pointer in values:
        uc.mem_write(base+0x16cb0,struct.pack('<Q',pointer))
        if execute(uc,base+0x4ed0)!=context_info_from_pointer(pointer):raise AssertionError('Context pointer predicate differs')
    for index in range(1000):
        pid=rng.getrandbits(32);fields=[rng.getrandbits(16) for _ in range(5)]
        uc.mem_write(base+0x16cb8,struct.pack('<I',pid))
        output=0x30004000;uc.mem_write(output,b'\x55'*32)
        uc.mem_write(0x20008028,struct.pack('<Q',fields[2]))
        uc.mem_write(0x20008030,struct.pack('<Q',fields[3]))
        uc.mem_write(0x20008038,struct.pack('<Q',fields[4]))
        uc.reg_write(UC_X86_REG_RCX,output);uc.reg_write(UC_X86_REG_RDX,rng.getrandbits(64))
        uc.reg_write(UC_X86_REG_R8,fields[0]);uc.reg_write(UC_X86_REG_R9,fields[1])
        execute(uc,base+0x28c0)
        header=RuntimeRequestHeader(pid,*fields).encode()
        if bytes(uc.mem_read(output,32))!=header*2+b'\x55'*4:raise AssertionError('Original runtime request header differs')
    initial_ids=[0,32766,32767,32768,65534,65535]+[rng.getrandbits(16) for _ in range(1000)]
    for initial in initial_ids:
        uc.mem_write(base+0x16cbc,struct.pack('<H',initial))
        uc.emu_start(base+0x4a96,base+0x4aa7,count=10)
        original=struct.unpack('<H',uc.mem_read(base+0x16cbc,2))[0]
        if uc.reg_read(UC_X86_REG_RIP)!=base+0x4aa7 or original!=RuntimeRequestIds(initial).next():
            raise AssertionError('Original runtime sequence differs')
    return {'sdk_exports':reports,'client_sha256':client_digest,'client_context_info_cases':len(values),
        'client_header_cases':1000,'client_sequence_cases':len(initial_ids),
        'rea_evidence_id':'ev_d1a2d8d40fd947374fb78a184f71e67d91ac655cbf01d0214660a5b0eca44a0d',
        'client_header_evidence_id':'ev_d5d5c12443ee9afa6ff916e91f75de309a79300f78e21ca04e4faedd126ee2e5',
        'client_transport_evidence_id':'ev_83350a4701170543ee0669e269133d4da5be24d2a3d0d49d07f181f6eff6a557',
        'scope':'Original SDK branching, flags, call arguments and return codes; client context-pointer predicate, 14-byte header and sequence arithmetic',
        'mocked_dependencies':['SDK ViveSR_GetContextInfo','SDK ViveSR_CreateContext'],
        'ipc_backend_implemented':False,'native_export_implemented':False,'hardware_accessed':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('sdk',nargs='+')
    parser.add_argument('--client',required=True);parser.add_argument('--output',required=True)
    args=parser.parse_args();result=verify(args.sdk,args.client)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
