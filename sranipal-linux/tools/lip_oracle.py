"""Isolated instruction-emulation oracle for the supplied lip numeric kernel.

No PE entrypoint, Windows loader, imports, syscalls, devices or firmware run.
This DOES emulate original vendor instructions; it is distinct from static
inspection and from a native Windows runtime/reference capture.
"""
import hashlib
from pathlib import Path
import struct

EXPECTED_SHA256 = "efd0df3462d76824f4cea61c40fd727d9ba137b1f62eec2219183c3cccf68b1f"

class LipOracle:
    STATE, OUTPUT, RAW, VECTOR, STACK = 0x20000000, 0x20001000, 0x20002000, 0x20003000, 0x30000000

    def __init__(self, dll, version=2):
        if version not in (1, 2):
            raise ValueError("Expected lip SDK version 1 or 2")
        self.version = version
        import pefile
        from unicorn import Uc, UC_ARCH_X86, UC_MODE_64, UC_PROT_READ, UC_PROT_WRITE, UC_PROT_EXEC, UC_HOOK_BLOCK
        from unicorn import x86_const as reg
        self.reg = reg
        blob = Path(dll).read_bytes()
        if hashlib.sha256(blob).hexdigest() != EXPECTED_SHA256:
            raise ValueError("Oracle supports only the supplied 1.3.1.1 lip module")
        pe = pefile.PE(data=blob)
        self.base = pe.OPTIONAL_HEADER.ImageBase
        self.uc = Uc(UC_ARCH_X86, UC_MODE_64)
        size = (pe.OPTIONAL_HEADER.SizeOfImage + 4095) & ~4095
        self.uc.mem_map(self.base, size, UC_PROT_READ|UC_PROT_EXEC)
        self.uc.mem_write(self.base, pe.get_memory_mapped_image())
        self.uc.mem_map(self.STATE, 0x4000, UC_PROT_READ|UC_PROT_WRITE)
        self.uc.mem_map(self.STACK, 0x10000, UC_PROT_READ|UC_PROT_WRITE)
        self.allowed = (0,0)
        def guard(uc, address, size, _):
            if not self.allowed[0] <= address < self.allowed[1]:
                uc.emu_stop()
                raise RuntimeError(f"Oracle escaped allowed numeric slice at {address:#x}")
        self.uc.hook_add(UC_HOOK_BLOCK, guard)
        self.uc.reg_write(reg.UC_X86_REG_MXCSR, 0x1f80)
        self.uc.reg_write(reg.UC_X86_REG_RBX, self.STATE)
        self.uc.reg_write(reg.UC_X86_REG_RDI, 0)
        # Leaf initialization slice: only numerical state stores, no STL calls.
        init_slice = (0x201c, 0x2281) if version == 1 else (0x6e2c, 0x7091)
        self._run(*init_slice)

    def _run(self, begin, end, allowed_end=None):
        self.allowed = (self.base+begin, self.base+(allowed_end or end))
        self.uc.emu_start(self.base+begin, self.base+end, timeout=1_000_000, count=1_000_000)
        if self.uc.reg_read(self.reg.UC_X86_REG_RIP) != self.base+end:
            raise RuntimeError("Oracle instruction/time limit reached before numeric slice completed")

    def state(self):
        return bytes(self.uc.mem_read(self.STATE, 0x310))

    def output(self):
        count = 27 if self.version == 1 else 60
        return struct.unpack(f"<{count}f", self.uc.mem_read(self.OUTPUT, count*4))

    def step(self, raw):
        raw = tuple(raw)
        if len(raw) != 30:
            raise ValueError("Expected 30 raw model outputs")
        self.uc.mem_write(self.RAW, struct.pack("<30f", *raw))
        # Process VA0x180007e90..7ea0 clears this newly allocated 60-float
        # destination for each frame before calling the numerical kernel.
        self.uc.mem_write(self.OUTPUT, bytes(60*4))
        self.uc.mem_write(self.VECTOR, struct.pack("<QQQ", self.RAW, self.RAW+120, self.RAW+120))
        self.uc.reg_write(self.reg.UC_X86_REG_RSP, self.STACK+0xff08)
        self.uc.reg_write(self.reg.UC_X86_REG_RCX, self.STATE)
        self.uc.reg_write(self.reg.UC_X86_REG_RDX, self.OUTPUT)
        self.uc.reg_write(self.reg.UC_X86_REG_R8, self.VECTOR)
        # Stop before the tail-call vector destructor. The numerical state and
        # output are complete here. Do not emulate allocators or external code.
        if self.version == 1:
            self._run(0x2850, 0x3b80, allowed_end=0x2ea3)
        else:
            self._run(0x7390, 0x7d4e)
        return self.output()
