#!/usr/bin/env python3
"""Verify original eye getters' early null and initialization returns."""
import argparse,hashlib,json,struct
from pathlib import Path
import pefile
from unicorn import Uc,UC_ARCH_X86,UC_MODE_64,UC_HOOK_CODE
from unicorn.x86_const import UC_X86_REG_RAX,UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8,UC_X86_REG_RSP,UC_X86_REG_RIP

HASHES={'58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e','ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7'}

def verify(paths):
    cases=[];hashes=[]
    for path in paths:
        raw=Path(path).read_bytes();digest=hashlib.sha256(raw).hexdigest()
        if digest not in HASHES:raise ValueError('Unexpected SRanipal SDK')
        hashes.append(digest);pe=pefile.PE(data=raw);base=pe.OPTIONAL_HEADER.ImageBase
        for name,entry,flag,check_enable in (('GetEyeData',0x7c90,0x16a20,True),('GetEyeData_v2',0x7e60,0x16a22,True),('GetEyeDataAndImage',0x9330,0x16a20,False)):
            for enabled in (0,1):
                for runtime in (0,1):
                    for module in (0,1):
                        uc=Uc(UC_ARCH_X86,UC_MODE_64);uc.mem_map(base,(pe.OPTIONAL_HEADER.SizeOfImage+4095)&~4095);uc.mem_write(base,pe.get_memory_mapped_image())
                        stack,stop=0x20000000,0x30000000
                        uc.mem_map(stack,0x10000);uc.mem_map(stop,0x1000)
                        uc.mem_write(stack+0x8000,struct.pack('<Q',stop));uc.reg_write(UC_X86_REG_RSP,stack+0x8000)
                        for reg in (UC_X86_REG_RCX,UC_X86_REG_RDX,UC_X86_REG_R8):uc.reg_write(reg,0)
                        for offset,value in ((0x16034,enabled),(0x16a01,runtime),(flag,module)):
                            uc.mem_write(base+offset,bytes((value,)))
                        def hook(machine,address,size,user):
                            if address!=base+0xc740:return
                            sp=machine.reg_read(UC_X86_REG_RSP)
                            machine.reg_write(UC_X86_REG_RIP,struct.unpack('<Q',machine.mem_read(sp,8))[0]);machine.reg_write(UC_X86_REG_RSP,sp+8)
                        uc.hook_add(UC_HOOK_CODE,hook);uc.emu_start(base+entry,stop,count=100)
                        actual=uc.reg_read(UC_X86_REG_RAX)&0xffffffff
                        expected=1034 if check_enable and not enabled else 1004 if runtime and module else 0xfffffffe
                        if uc.reg_read(UC_X86_REG_RIP)!=stop or actual!=expected:raise AssertionError((name,enabled,runtime,module,actual,expected))
                        cases.append({'version':digest,'function':name,'enabled':enabled,'runtime':runtime,'module':module,'result':-2 if expected==0xfffffffe else expected})
        # Exercise the other public APIs with the same disabled policy. Initial
        # obtains its setting through the settings getter, so supply zero there.
        for name,entry in (('SetEyeParameter',0x8070),('GetEyeParameter',0x80b0),
                           ('LaunchEyeCalibration',0x80e0),('IsUserNeedCalibration',0x8520),
                           ('EyeCalibration_Initial',0x9140),('EyeCalibration_Release',0x91c0),
                           ('EyeCalibration_SendCommand',0x9210),('EyeCalibration_GetLastCommandError',0x92a0)):
            uc.mem_write(base+0x16034,b'\0')
            output=stack+0x1000
            uc.mem_write(output,b'ABCD')
            uc.mem_write(stack+0x8000,struct.pack('<Q',stop))
            uc.reg_write(UC_X86_REG_RSP,stack+0x8000)
            uc.reg_write(UC_X86_REG_RCX,0)
            uc.reg_write(UC_X86_REG_RDX,output)
            if name=='EyeCalibration_Initial':
                uc.mem_write(base+0x18c0,bytes.fromhex('31c0c3'))  # setting query returns zero
            uc.emu_start(base+entry,stop,count=100)
            poll=name=='EyeCalibration_GetLastCommandError'
            actual=uc.reg_read(UC_X86_REG_RAX)&(0xff if poll else 0xffffffff)
            if (actual!=(1 if poll else 1034) or uc.reg_read(UC_X86_REG_RIP)!=stop or
                    bytes(uc.mem_read(output,4))!=b'ABCD'):
                raise AssertionError((name,actual))
            cases.append({'version':digest,'function':name,'enabled':0,'result':actual})
    return {'sha256':hashes,'cases':cases,'method':'Emulated isolated getter early-return paths and disabled API paths with mocked stack-cookie check and calibration initialization setting query',
            'limitations':'No Windows configuration discovery, runtime initialization, non-null tracking data path or hardware verification'}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',nargs='+');p.add_argument('--output',required=True)
    a=p.parse_args();result=verify(a.dll);Path(a.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
