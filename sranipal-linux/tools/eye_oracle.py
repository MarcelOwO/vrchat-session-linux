"""Bounded original-instruction eye-expression oracle, not a live tracker.

Emulates the identified initializer and postprocessor plus their internal STL
helpers. Only malloc/free/memmove/memset imports have private-memory models.
Every other import is rejected. No Windows loader, DllMain, devices, clocks,
network, filesystem imports or native vendor process are run.
"""
from collections import Counter
import hashlib
from pathlib import Path
import struct
import math

EXPECTED_SHA256="3cb2946f09410441543b96e0d0c60cef413279d2781d8406d931c6bf06ff6d82"

class EyeOracle:
    STATE,OBJECT,OUTPUT,VECTOR=0x20000000,0x20001000,0x20002000,0x20003000
    STACK,TRAPS,HEAP=0x30000000,0x40000000,0x50000000
    HEAP_SIZE=0x1000000

    def __init__(self,dll,*,version=2):
        if type(version) is not int or version not in (1,2):raise ValueError("Select eye predictor version 1 or 2")
        self.version=version
        import pefile
        from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_PROT_READ,UC_PROT_WRITE,UC_PROT_EXEC,UC_HOOK_BLOCK
        from unicorn import x86_const as reg
        self.reg=reg
        blob=Path(dll).read_bytes()
        if hashlib.sha256(blob).hexdigest()!=EXPECTED_SHA256:
            raise ValueError("Eye oracle requires the supplied 1.3.1.1 DLL")
        pe=pefile.PE(data=blob);self.base=pe.OPTIONAL_HEADER.ImageBase
        self.uc=Uc(UC_ARCH_X86,UC_MODE_64)
        image_size=(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095
        self.uc.mem_map(self.base,image_size,UC_PROT_READ|UC_PROT_EXEC)
        self.uc.mem_write(self.base,pe.get_memory_mapped_image())
        self.uc.mem_map(self.STATE,0x4000,UC_PROT_READ|UC_PROT_WRITE)
        self.uc.mem_map(self.STACK,0x10000,UC_PROT_READ|UC_PROT_WRITE)
        self.uc.mem_map(self.TRAPS,0x1000,UC_PROT_READ|UC_PROT_EXEC)
        self.uc.mem_map(self.HEAP,self.HEAP_SIZE,UC_PROT_READ|UC_PROT_WRITE)
        self.imports={};self.import_calls=Counter();self.allocations={};self.cursor=0
        for d in pe.DIRECTORY_ENTRY_IMPORT:
            for item in d.imports:
                address=self.TRAPS+0x10*(len(self.imports)+1)
                if address>=self.TRAPS+0x1000:raise RuntimeError("Too many import traps")
                self.imports[address]=item.name.decode() if item.name else "ordinal:"+str(item.ordinal)
                self.uc.mem_write(item.address,struct.pack("<Q",address))
        text=next(s for s in pe.sections if s.Name.rstrip(b"\0")==b".text")
        self.text_range=(self.base+text.VirtualAddress,self.base+text.VirtualAddress+text.Misc_VirtualSize)
        def guard(uc,address,size,_):
            if address in self.imports:
                self._import(self.imports[address]);return
            if not self.text_range[0]<=address<self.text_range[1]:
                raise RuntimeError(f"Eye oracle escaped source text at {address:#x}")
        self.uc.hook_add(UC_HOOK_BLOCK,guard)
        self.uc.reg_write(reg.UC_X86_REG_MXCSR,0x1f80)
        self.uc.mem_write(self.OBJECT+8,struct.pack("<Q",self.STATE))
        self._invoke(0x10200,rcx=self.STATE)
        if self.allocations:raise RuntimeError("Unexpected initializer-owned dynamic allocations")

    def _allocate(self,length):
        if not 0<=length<=1024*1024:raise RuntimeError("Eye oracle allocation limit")
        aligned=max(16,(length+15)&~15)
        if self.cursor+aligned>self.HEAP_SIZE:raise RuntimeError("Eye oracle private heap exhausted")
        address=self.HEAP+self.cursor;self.cursor+=aligned
        self.uc.mem_write(address,bytes(aligned))
        self.allocations[address]=length
        return address

    def _import(self,name):
        r=self.reg;uc=self.uc
        a,b,c=[uc.reg_read(x) for x in (r.UC_X86_REG_RCX,r.UC_X86_REG_RDX,r.UC_X86_REG_R8)]
        if name=="malloc":result=self._allocate(a)
        elif name=="free":
            if a and a not in self.allocations:raise RuntimeError("Eye oracle invalid private free")
            self.allocations.pop(a,None);result=0
        elif name in ("memmove","memset"):
            if c>1024*1024:raise RuntimeError("Eye oracle memory-operation limit")
            data=bytes(uc.mem_read(b,c)) if name=="memmove" else bytes([b&255])*c
            if c:uc.mem_write(a,data)
            result=a
        else:
            raise RuntimeError(f"Unsupported eye oracle import: {name}")
        self.import_calls[name]+=1
        rsp=uc.reg_read(r.UC_X86_REG_RSP)
        target=struct.unpack("<Q",uc.mem_read(rsp,8))[0]
        uc.reg_write(r.UC_X86_REG_RAX,result)
        uc.reg_write(r.UC_X86_REG_RSP,rsp+8)
        uc.reg_write(r.UC_X86_REG_RIP,target)

    def _invoke(self,rva,*,rcx,xmm=(),stack_args=()):
        r=self.reg;uc=self.uc;rsp=self.STACK+0xff08
        uc.reg_write(r.UC_X86_REG_RSP,rsp)
        uc.mem_write(rsp,struct.pack("<Q",self.TRAPS))
        uc.reg_write(r.UC_X86_REG_RCX,rcx)
        for index,value in enumerate(xmm,1):
            bits=struct.unpack("<I",struct.pack("<f",value))[0]
            uc.reg_write(getattr(r,"UC_X86_REG_XMM"+str(index)),bits)
        for index,value in enumerate(stack_args):
            uc.mem_write(rsp+0x28+index*8,struct.pack("<Q",value))
        uc.emu_start(self.base+rva,self.TRAPS,timeout=2_000_000,count=2_000_000)
        if uc.reg_read(r.UC_X86_REG_RIP)!=self.TRAPS:
            raise RuntimeError("Eye oracle instruction/time limit exceeded")

    def state(self):return bytes(self.uc.mem_read(self.STATE,0x360))

    def step(self,raw,*,left_origin_valid=False,right_origin_valid=False):
        raw=tuple(raw)
        if len(raw)!=5 or not all(math.isfinite(x) and x>=0 for x in raw):
            raise ValueError("Eye oracle requires five finite nonnegative raw outputs")
        if type(left_origin_valid) is not bool or type(right_origin_valid) is not bool:
            raise ValueError("Supply explicit per-eye origin-validity booleans")
        if self.allocations:raise RuntimeError("Prior eye kernel did not release its temporary allocations")
        self.cursor=0
        source=self._allocate(20)
        self.uc.mem_write(source,struct.pack("<5f",*raw))
        self.uc.mem_write(self.VECTOR,struct.pack("<QQQ",source,source+20,source+20))
        slots = 6 if self.version == 1 else 30
        guard = bytes([0xa5])*16
        self.uc.mem_write(self.OUTPUT-16,guard+bytes(slots*4)+guard)
        # Both Process callers load 0.2, 0.5, 0.5 (v1 RVA 0x419d, v2 RVA 0xe2bf).
        self._invoke(0xefb0 if self.version==1 else 0xf8a0,rcx=self.OBJECT,xmm=(.2,.5,.5),
                     stack_args=(self.OUTPUT,self.VECTOR,int(left_origin_valid),int(right_origin_valid)))
        if self.allocations:raise RuntimeError("Eye kernel retained unexpected dynamic allocations")
        if self.uc.mem_read(self.OUTPUT-16,16)!=guard or self.uc.mem_read(self.OUTPUT+slots*4,16)!=guard:
            raise RuntimeError("Eye kernel wrote outside its output")
        return struct.unpack(f"<{slots}f",self.uc.mem_read(self.OUTPUT,slots*4))
