#!/usr/bin/env python3
"""Compare eye-stream subscriptions and removals against the USB platform service."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE,UC_HOOK_MEM_READ
from unicorn.x86_const import UC_X86_REG_ESP,UC_X86_REG_EBP,UC_X86_REG_EDI,UC_X86_REG_EAX,UC_X86_REG_EIP,UC_X86_REG_ECX
from sranipal_linux.tobii_commands import stream_subscribe, stream_unsubscribe

EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify(path):
    blob=Path(path).read_bytes()
    if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Unexpected service executable')
    pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase;image=pe.get_memory_mapped_image()
    def data(address,size):return image[address-base:address-base+size]
    for address,selector in ((0x63d4b0,6),(0x63d410,12)):
        ins=data(address,8)
        if ins[:2]!=bytes((0x6a,selector)) or ins[2]!=0xe8 or address+7+struct.unpack('<i',ins[3:7])[0]!=0x63f8e0 or ins[7]!=0xc3:
            raise AssertionError('Unexpected selector stub')
    if data(0x63f93b,4)!=b'\x6a\0\x6a\0':raise AssertionError('Subscription vector arguments changed')
    call=data(0x63f948,5)
    if call[0]!=0xe8 or 0x63f94d+struct.unpack('<i',call[1:])[0]!=0x410e00:raise AssertionError('Unexpected builder target')
    uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,image)
    memory,stack,stop=0x20000000,0x30000000,0x40000000
    uc.mem_map(memory,0x20000);uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
    rng=random.Random(0x63f8e0);count=0
    for selector,wire in ((6,0x505),(12,0x508)):
        for _ in range(100):
            identity=rng.randrange(1,0xffffffff);tracker=memory;buffer=memory+0x10000;frame=stack+0x8000
            uc.mem_write(tracker+0x1bc,struct.pack('<I',identity-1))
            uc.mem_write(tracker+0x5cc,struct.pack('<II',buffer,4096))
            uc.mem_write(frame+8,struct.pack('<I',selector))
            uc.reg_write(UC_X86_REG_EDI,tracker);uc.reg_write(UC_X86_REG_EBP,frame);uc.reg_write(UC_X86_REG_ESP,frame-0x100)
            uc.emu_start(0x63f929,0x63f948,count=20)
            sp=uc.reg_read(UC_X86_REG_ESP);args=struct.unpack('<6I',uc.mem_read(sp,24))
            if args!=(identity,selector,0,0,buffer,4096):raise AssertionError('Unexpected builder arguments')
            uc.mem_write(sp-4,struct.pack('<I',stop));uc.reg_write(UC_X86_REG_ESP,sp-4)
            uc.emu_start(0x410e00,stop,count=100000)
            expected=stream_subscribe(identity,wire,fields=()).encode();length=uc.reg_read(UC_X86_REG_EAX)
            if uc.reg_read(UC_X86_REG_EIP)!=stop or length!=len(expected) or bytes(uc.mem_read(buffer,length))!=expected:
                raise AssertionError('Empty subscription differs')
            count+=1
    # Execute the USB tracker methods from their per-stream vtable stubs,
    # including serialization and cleanup. Only the transport call is replaced.
    uc.mem_map(0, 0x1000)  # Windows x86 exception-chain head (fs:[0]).
    tracker, buffer, sp = memory, memory+0x10000, stack+0x8000
    version_slot = tracker+0x1c4
    transactions = []
    version_reads = []
    def capture_transfer(machine, address, size, _):
        current = machine.reg_read(UC_X86_REG_ESP)
        resume, data, length, timeout, flags = struct.unpack('<5I', machine.mem_read(current, 20))
        if machine.reg_read(UC_X86_REG_ECX) != tracker or (data, timeout, flags) != (buffer, 3000000, 0):
            raise AssertionError('Unexpected platform transaction parameters')
        transactions.append(bytes(machine.mem_read(data, length)))
        machine.reg_write(UC_X86_REG_EAX, transfer_result)
        machine.reg_write(UC_X86_REG_ESP, current+20)
        machine.reg_write(UC_X86_REG_EIP, resume)
    def observe_version(machine, access, address, size, value, _):
        version_reads.append(address)
    uc.hook_add(UC_HOOK_CODE, capture_transfer, begin=0x63fd80, end=0x63fd80)
    uc.hook_add(UC_HOOK_MEM_READ, observe_version, begin=version_slot, end=version_slot+3)
    # (wire id, subscribe entry, unsubscribe entry)
    streams = ((0x505, 0x63d4b0, 0x63d4a0), (0x508, 0x63d410, 0x63d400),
               (0x509, 0x63d3b0, 0x63d3a0), (0x50b, 0x63d3f0, 0x63d3e0))
    operation_cases = 0
    for version in range(0x10000, 0x10009):
        uc.mem_write(version_slot, struct.pack('<I', version))
        for stream, start, end in streams:
            for builder, entry in ((stream_subscribe, start), (stream_unsubscribe, end)):
                for transfer_result in (0, 2, 7):
                    identity = rng.randrange(1, 0xffffffff)
                    uc.mem_write(tracker+0x1bc, struct.pack('<I', identity-1))
                    uc.mem_write(sp, struct.pack('<I', stop))
                    uc.reg_write(UC_X86_REG_ESP, sp)
                    uc.reg_write(UC_X86_REG_ECX, tracker)
                    transactions.clear()
                    uc.emu_start(entry, stop, count=100000)
                    if uc.reg_read(UC_X86_REG_EIP) != stop or uc.reg_read(UC_X86_REG_EAX) != transfer_result:
                        raise AssertionError('USB stream method did not propagate transport status')
                    if transactions != [builder(identity, stream).encode()]:
                        raise AssertionError('USB stream transaction differs')
                    operation_cases += 1
    if version_reads:
        raise AssertionError('A USB stream method consulted the negotiated version')
    return {'service_sha256':EXPECTED,'cases':count,'stream_ids':[0x505,0x508],
            'selector_stub_evidence':['ev_f2c8f0ac4251983d540d4ed4bb2f97a5873c3eed4fc1e53034ae633ca2acd123',
                                      'ev_584f6b69d2e17da02a9e7e21914f01a255371847ef02464a4c83b97ef61d5e01'],
            'subscription_method_evidence':'ev_802d99b24a13d82ab20868def51a1be0a3246ee18a46a6b90587ba8ffb13b7f9',
            'usb_method_cases':operation_cases, 'negotiated_versions':list(range(0x10000, 0x10009)),
            'verified_method_streams':[hex(wire) for wire, _, _ in streams],
            'version_reads_by_usb_methods':len(version_reads), 'stubbed_transport_statuses':[0,2,7],
            'method':'Original USB stream entry points with an idle lock, per-stream selectors, serializers and return paths; USB transaction replaced by a local stub',
            'limitations':'Device stream availability, higher-level SDK capability checks, wire traffic and device acceptance were not measured.',
            'device_semantics_of_empty_field_list':'unknown','hardware_verified':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('service');p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.service);Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
