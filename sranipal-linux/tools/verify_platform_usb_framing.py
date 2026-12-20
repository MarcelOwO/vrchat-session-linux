#!/usr/bin/env python3
"""Check original USB OUT chunk construction in isolated service code."""
import argparse,gc,hashlib,json,random,struct
from pathlib import Path
from sranipal_linux.tobii_link import PlatformUsbFramer, platform_usb_writes
from sranipal_linux.tobii_commands import TobiiCommand
from sranipal_linux.usbfs_input import READ_BYTES, READ_DEPTH
EXPECTED='5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1'

def verify_input_queue(uc, state, stack):
    """Run the original bulk-IN allocation loop and successful completion handoff."""
    from unicorn import UC_HOOK_CODE
    from unicorn.x86_const import (UC_X86_REG_EAX, UC_X86_REG_EBP, UC_X86_REG_EBX,
                                   UC_X86_REG_EDI, UC_X86_REG_EIP, UC_X86_REG_ESI, UC_X86_REG_ESP)
    allocated, submitted, dispatched = [], [], []
    def intercept(cpu, address, size, _):
        sp = cpu.reg_read(UC_X86_REG_ESP)
        ret, arg = struct.unpack('<II', cpu.mem_read(sp, 8))
        if address == 0x409e40:
            handle, slot, endpoint, buffer, length = struct.unpack('<5I', cpu.mem_read(sp+4, 20))
            allocated.append((slot, endpoint, buffer, length))
            cpu.reg_write(UC_X86_REG_EAX, 0x50000000 + slot)
        elif address == 0x40a0b0:
            submitted.append(arg)
        else:
            dispatched.append(struct.unpack('<I', cpu.mem_read(sp+8, 4))[0])
            cpu.reg_write(UC_X86_REG_EAX, 1)
        cpu.reg_write(UC_X86_REG_ESP, sp+4)
        cpu.reg_write(UC_X86_REG_EIP, ret)
    hooks = [uc.hook_add(UC_HOOK_CODE, intercept, begin=p, end=p) for p in (0x409e40,0x40a0b0,0x40b2e0)]
    try:
        uc.reg_write(UC_X86_REG_ESP, stack+0xf000)
        uc.reg_write(UC_X86_REG_EBP, stack+0xf800)
        uc.reg_write(UC_X86_REG_ESI, state)
        uc.reg_write(UC_X86_REG_EBX, state+0x128)
        uc.reg_write(UC_X86_REG_EDI, 0)
        uc.emu_start(0x40ada2, 0x40adce, count=200)
        expected_handles = [0x50000000+i for i in range(READ_DEPTH)]
        if (uc.reg_read(UC_X86_REG_EIP) != 0x40adce or submitted != expected_handles or
                allocated != [(i, 0x83, state+0x12c+i*(READ_BYTES+4), READ_BYTES) for i in range(READ_DEPTH)]):
            raise AssertionError('Original input queue and Linux slots differ')
        handle = expected_handles[2]
        uc.reg_write(UC_X86_REG_ESI, handle)
        uc.reg_write(UC_X86_REG_EDI, state)
        uc.emu_start(0x40b6a4, 0x40b6cb, count=50)
        if uc.reg_read(UC_X86_REG_EIP) != 0x40b6cb or dispatched != [handle] or submitted[READ_DEPTH:] != [handle]:
            raise AssertionError('Original input completion was not resubmitted')
    finally:
        for hook in hooks:
            uc.hook_del(hook)
    return {'depth':READ_DEPTH, 'endpoint':0x83, 'bytes_per_request':READ_BYTES,
            'successful_completion_resubmits_same_slot':True}

def verify_incoming_dispatch(uc, state, source, stack):
    """Compare per-read delivery with the original dispatcher and a stub USB endpoint."""
    from unicorn import UC_HOOK_CODE
    from unicorn.x86_const import UC_X86_REG_EAX, UC_X86_REG_EIP, UC_X86_REG_ESP
    from sranipal_linux.tobii_protocol import ServiceFramer
    callback, stop = 0x31000000, 0x31000800
    uc.mem_map(callback, 0x1000)
    selected = 1
    channels = [ServiceFramer() for _ in range(3)]
    reference = []
    piece = b''
    def intercept(cpu, address, size, _):
        sp = cpu.reg_read(UC_X86_REG_ESP)
        ret, arg = struct.unpack('<II', cpu.mem_read(sp, 8))
        if address == 0x409f80:
            out, = struct.unpack('<I', cpu.mem_read(sp+8, 4))
            cpu.mem_write(out, struct.pack('<III', source, len(piece), 0))
            cpu.reg_write(UC_X86_REG_EAX, 0)
        elif address == callback:
            _, _, _, _, channel, data, length = struct.unpack('<7I', cpu.mem_read(arg, 28))
            messages = channels[channel].feed(bytes(cpu.mem_read(data, length)))
            if channel == selected:
                reference.extend(messages)
        cpu.reg_write(UC_X86_REG_ESP, sp+4)
        cpu.reg_write(UC_X86_REG_EIP, ret)
    for address in (callback, 0x409f80, 0x40de70, 0x40de90):
        uc.hook_add(UC_HOOK_CODE, intercept, begin=address, end=address)
    def event(opcode, payload):
        return struct.pack('>6I', 0x53, 0, 0, opcode, 0, len(payload)+2) + b'\0\0' + payload
    def envelope(mask, body):
        return struct.pack('<II', mask, 8+len(body)) + body
    first = event(0x505, b'measurement')
    second = event(0x508, bytes(20200))
    wire = (envelope(2, first+second[:19000]) + envelope(5, first)
            + envelope(2, second[19000:]) + envelope(7, first))
    observed = {}
    for width in (127, 512, 4096, 16384, len(wire)):
        uc.mem_write(state, bytes(0x11200))
        for index, inner in enumerate(channels):
            inner.reset()
            uc.mem_write(state+0x38+index*20, struct.pack('<IIB', callback, index, 1))
        framer = PlatformUsbFramer(channel=selected)
        counts = []
        for offset in range(0, len(wire), width):
            piece = wire[offset:offset+width]
            uc.mem_write(source, piece)
            sp = stack+0xf000
            uc.mem_write(sp, struct.pack('<3I', stop, state, 123))
            uc.reg_write(UC_X86_REG_ESP, sp)
            reference.clear()
            uc.emu_start(0x40b2e0, stop, count=10000)
            if uc.reg_read(UC_X86_REG_EIP) != stop or [p.message for p in framer.feed(piece)] != reference:
                raise AssertionError(f'Incremental dispatch mismatch at read {offset} of width {width}')
            counts.append(len(reference))
        if sum(counts) != 3 or not counts[0]:
            raise AssertionError('Missing first-read delivery or dropped service message')
        framer.finish()
        observed[width] = {'reads':len(counts), 'messages_after_first_read':counts[0], 'total':sum(counts)}
    return observed

def verify(path):
 gc.disable()
 import pefile
 from unicorn import Uc,UC_ARCH_X86,UC_MODE_32,UC_HOOK_CODE
 from unicorn.x86_const import UC_X86_REG_EAX,UC_X86_REG_EBP,UC_X86_REG_ESP,UC_X86_REG_EDX,UC_X86_REG_ESI,UC_X86_REG_EDI,UC_X86_REG_EIP
 blob=Path(path).read_bytes()
 if hashlib.sha256(blob).hexdigest()!=EXPECTED:raise ValueError('Wrong source artifact')
 pe=pefile.PE(data=blob);base=pe.OPTIONAL_HEADER.ImageBase
 uc=Uc(UC_ARCH_X86,UC_MODE_32);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
 state=0x20000000;source=0x21000000;stack=0x30000000
 uc.mem_map(state,0x20000);uc.mem_map(source,0x200000);uc.mem_map(stack,0x10000)
 def hook(uc,address,size,_):
  if address==0x5d2610:
   sp=uc.reg_read(UC_X86_REG_ESP);ret,dest,src,length=struct.unpack('<4I',uc.mem_read(sp,16))
   uc.mem_write(dest,bytes(uc.mem_read(src,length)));uc.reg_write(UC_X86_REG_EAX,dest)
   uc.reg_write(UC_X86_REG_ESP,sp+4);uc.reg_write(UC_X86_REG_EIP,ret)
 uc.hook_add(UC_HOOK_CODE,hook)
 rng=random.Random(0x40b130);count=0
 lengths=[24,511,512,513,1024,4087,4088,4096,8192,65500]+[rng.randrange(26,40000) for _ in range(100)]
 for size in lengths:
  # Inner header is valid; body is unconstrained after its two-byte prefix.
  body=rng.randbytes(size-26) if size>=26 else b''
  inner=TobiiCommand(1010,1,body).encode()
  channel=rng.randrange(12);chunks=platform_usb_writes(inner,channel=channel);offset=0
  uc.mem_write(source,inner);uc.mem_write(state+0x10,struct.pack('<H',channel))
  for expected in chunks:
   ebp=stack+0x8000;uc.mem_write(ebp-4,struct.pack('<I',state))
   uc.mem_write(ebp+0x10,struct.pack('<I',source));uc.reg_write(UC_X86_REG_EBP,ebp)
   uc.reg_write(UC_X86_REG_ESP,ebp-0x100);uc.reg_write(UC_X86_REG_EDX,state)
   uc.reg_write(UC_X86_REG_ESI,len(inner)-offset);uc.reg_write(UC_X86_REG_EDI,offset)
   uc.emu_start(0x40b130,0x40b1b9,count=1000)
   if uc.reg_read(UC_X86_REG_EIP)!=0x40b1b9:raise AssertionError('Source chunk did not finish')
   actual=bytes(uc.mem_read(state+0x10138,len(expected)))
   if actual!=expected:raise AssertionError(f'Chunk mismatch size={size}, offset={offset}')
   offset+=len(expected)-8;count+=1
  if offset!=len(inner):raise AssertionError('Incomplete translation')
 for _ in range(1000):
  mask=rng.randrange(2**32);total=rng.randrange(9,1000000)
  uc.mem_write(state+0x1113c,struct.pack('<II',mask,total))
  uc.reg_write(UC_X86_REG_EDI,state);uc.emu_start(0x40b45b,0x40b4d0,count=100)
  stored_mask,total_field,remaining=struct.unpack('<III',uc.mem_read(state+0x11148,12))
  mode=struct.unpack('<I',uc.mem_read(state+0x11138,4))[0]
  if (mode,stored_mask,total_field,remaining)!=(1,mask,total,total-8):raise AssertionError('Incoming header mismatch')
 if pe.get_data(0xada2,21) != bytes.fromhex('68004000008d43045068830000005756e889f0ffff'):
  raise AssertionError('Unexpected platform bulk input endpoint or read size')
 queue = verify_input_queue(uc, state, stack)
 incoming = verify_incoming_dispatch(uc, state, source, stack)
 return {'service_sha256':EXPECTED,'message_cases':len(lengths),'fragment_cases':count,
         'incoming_header_cases':1000,'incoming_mask_and_total_length_match':True,
         'bulk_input_request_bytes':16384, 'input_queue':queue, 'incremental_delivery_by_read_size':incoming,
         'all_outgoing_fragment_bytes_match':True,'method':'Original output and input dispatcher instructions, with USB completion, locks, memcpy and channel callbacks stubbed',
         'device_commands_transmitted':False,'hardware_verified':False}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('executable',type=Path);p.add_argument('--output',type=Path,required=True)
 a=p.parse_args();result=verify(a.executable);a.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
