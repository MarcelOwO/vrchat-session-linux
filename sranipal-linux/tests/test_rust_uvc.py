"""Native UVC codecs and adapter tests; no physical device operations."""
import ctypes as C
import errno
import gc
import os
from pathlib import Path
import random
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from sranipal_linux import rust_uvc
from sranipal_linux.lip_uvc import extension_units, select_camera_extension, FacialSensorControlError
from sranipal_linux.lip_runtime import FacialPackingQueryError
from sranipal_linux.lip_v4l2 import FacialV4L2Capture
from sranipal_linux.rust_usb_io import Response
from sranipal_linux.uvc_backend import uvc_backend
from test_rust_v4l2 import Boundary, CANDIDATE


def descriptor():
    from sranipal_linux.lip_property_call import PROPERTY_SET_GUID_BYTES
    return bytes([9,2,44,0,1,1,0,128,50,9,4,0,0,0,14,1,0,0,26,0x24,6,6])+PROPERTY_SET_GUID_BYTES+bytes([2,1,1,1,3,0])


def encoded(unit):
    return struct.pack('<4I',unit.configuration,unit.interface,unit.alternate,unit.unit)+unit.guid+struct.pack('<I',len(unit.controls))+unit.controls


class ManagedBoundary(Boundary):
    def __init__(self):
        super().__init__();self.starts=[];self.start_error=0;self.start_errno=0;self.cleanup_error=0
    def srl_v4l2_start_facial(self,handle,flags,response):
        self.starts.append((handle,flags));self.state=5 if self.start_error else 2
        C.cast(response,C.POINTER(Response))[0]=Response(errno=self.start_errno)
        return self.start_error
    def srl_v4l2_call(self,handle,op,timeout,output,capacity,response):
        if op!=8:return super().srl_v4l2_call(handle,op,timeout,output,capacity,response)
        self.calls.append((handle,op,timeout))
        raw=struct.pack('<20I2Q',1,6,64,11,0,0,1,1,1,0x55,1,12,self.start_error,self.start_errno,
                        self.cleanup_error,errno.EIO if self.cleanup_error else 0,2,0,0,0,41,11)
        assert capacity==len(raw);C.memmove(output,raw,len(raw))
        C.cast(response,C.POINTER(Response))[0]=Response(written=len(raw));return 0


class NativeUvcTests(unittest.TestCase):
    def test_descriptor_parser_and_selection_match_python(self):
        rng=random.Random(812);raw=descriptor()
        cases=[b'',raw]+[raw[:i] for i in range(1,len(raw))]
        for _ in range(1000):
            data=bytearray(raw)
            for _ in range(rng.randrange(1,5)):data[rng.randrange(len(data))]=rng.randrange(256)
            cases.append(bytes(data))
        for data in cases:
            try:units=extension_units(data)
            except ValueError:
                with self.assertRaises(ValueError):rust_uvc.transform(1,0,data)
                continue
            self.assertEqual(rust_uvc.transform(1,0,data),struct.pack('<I',len(units))+b''.join(encoded(u) for u in units))
            for config,iface in [(1,None),(2,None),(1,0),(1,1)]:
                option=config|(0 if iface is None else 0x10000|(iface<<8))
                try:unit=select_camera_extension(units,configuration=config,interface=iface)
                except ValueError:
                    with self.assertRaises(ValueError):rust_uvc.transform(2,option,data)
                else:self.assertEqual(rust_uvc.transform(2,option,data),encoded(unit))

    def test_replay_mutations_signed_status_and_script_exhaustion(self):
        request=b'AB';writes=[(-1,b'CD'),(0,b'EF')];reads=[(0,b'\x55G'),(0,b'\x56H')]
        result=rust_uvc.replay(request,writes,reads)
        self.assertEqual(result['buffer'],b'HF');self.assertEqual(result['wait_count'],2)
        self.assertEqual(result['write_inputs'],(b'AB',b'CD'));self.assertEqual(result['read_inputs'],(b'\0\0',b'\x55G'))
        with self.assertRaises(ValueError):rust_uvc.replay(request,[],reads)
        for bad in [True,2**31,-2**31-1]:
            with self.assertRaises(ValueError):rust_uvc.replay(request,[(bad,request)],reads)

    def test_ffi_errors_leave_outputs_unchanged_and_allow_input_alias(self):
        lib=rust_uvc.library();out=C.create_string_buffer(b'X'*256,256);response=Response(7,8,9,10);old=bytes(response)
        for action,option,data,cap in [(1,0,b'bad',256),(3,16,b'',256),(3,64,b'',1),(7,0,b'',256)]:
            self.assertNotEqual(lib.srl_uvc_transform(action,option,data,len(data),out,cap,C.byref(response)),0)
            self.assertEqual(bytes(response),old);self.assertEqual(out.raw,b'X'*256)
        req=b'AB';self.assertNotEqual(lib.srl_uvc_replay(req,2,b'',0,b'',0,0,out,256,C.byref(response)),0)
        self.assertEqual(bytes(response),old);self.assertEqual(out.raw,b'X'*256)
        self.assertEqual(lib.srl_uvc_transform(4,64,b'',0,out,256,C.cast(out,C.POINTER(Response))),1)
        raw=descriptor();C.memmove(out,raw,len(raw))
        self.assertEqual(lib.srl_uvc_transform(1,0,out,len(raw),out,256,C.byref(response)),0)
        self.assertEqual(out.raw[:response.written],rust_uvc.transform(1,0,raw))
        response=Response(7,8,9,10);old=bytes(response)
        self.assertEqual(lib.srl_v4l2_start_facial(0,8,C.byref(response)),1)
        self.assertEqual(lib.srl_v4l2_start_facial(0,0,C.byref(response)),5)
        self.assertEqual(bytes(response),old)

    def test_ioctl_layout_matches_installed_linux_headers(self):
        lib=rust_uvc.library();fn=lib.srl_uvc_io_layout
        fn.argtypes=[C.POINTER(C.c_uint64),C.c_size_t];fn.restype=C.c_int32
        values=(C.c_uint64*4)();self.assertEqual(fn(values,4),0)
        source='''#include <linux/uvcvideo.h>
#include <sys/ioctl.h>
#include <stddef.h>
#include <stdio.h>
#include "sranipal_uvc.h"
#include "sranipal_v4l2.h"
int main(void){printf("%lu %zu %zu %zu",(unsigned long)UVCIOC_CTRL_QUERY,sizeof(struct uvc_xu_control_query),offsetof(struct uvc_xu_control_query,size),offsetof(struct uvc_xu_control_query,data));return 0;}'''
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'abi.c';path.write_text(source);binary=Path(directory)/'abi'
            subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-I',str(Path(__file__).resolve().parents[1]/'rust/include'),str(path),'-o',str(binary)],check=True,capture_output=True)
            actual=list(map(int,subprocess.check_output([str(binary)],text=True).split()))
        self.assertEqual(list(values),actual);self.assertEqual(actual[1:],[16,4,8])

    def native(self,fake):
        from contextlib import ExitStack
        stack=ExitStack();self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ,SRANIPAL_LINUX_UVC='rust',SRANIPAL_LINUX_V4L2='rust'))
        stack.enter_context(patch('sranipal_linux.rust_uvc.library',return_value=fake))
        stack.enter_context(patch('sranipal_linux.rust_uvc.configure',return_value=fake))
        stack.enter_context(patch('sranipal_linux.rust_v4l2.library',return_value=fake))
        stack.enter_context(patch('sranipal_linux.lip_uvc.FacialStreamControl',side_effect=AssertionError('Python UVC called')))
        return stack

    def test_native_transaction_does_not_call_python_controls_and_finalizes_once(self):
        fake=ManagedBoundary();self.native(fake)
        capture=FacialV4L2Capture(CANDIDATE,configure_facial_sensor=True,query_facial_packing=True)
        self.assertEqual(fake.starts,[(42,5)]);self.assertEqual([op for _,op,_ in fake.calls],[1,8])
        self.assertTrue(capture.detected_swap_halves);self.assertEqual(capture.stream_start_exchange,{'completion_marker_seen':False,'last_marker':85,'write_calls':1,'read_calls':12})
        self.assertEqual(len(capture.read().pixels),320000)
        del capture;gc.collect();self.assertEqual(fake.closes,[42])
        self.assertFalse(any(op in (2,3,5,6) for _,op,_ in fake.calls))

    def test_native_errors_keep_fatal_sensor_and_packing_types(self):
        fake=ManagedBoundary();self.native(fake)
        for status,exception in [(15,FacialSensorControlError),(16,FacialSensorControlError),(17,FacialPackingQueryError),(12,FacialSensorControlError)]:
            fake.start_error=status;fake.start_errno=errno.EIO
            with self.assertRaises(exception):FacialV4L2Capture(CANDIDATE,configure_facial_sensor=True,query_facial_packing=True)
        self.assertEqual(fake.closes,[42]*4)
        self.assertFalse(any(op in (2,3,5,6) for _,op,_ in fake.calls))

    def test_native_packing_connects_to_both_models_and_sdk_outputs(self):
        from sranipal_linux.lip_runtime import FacialRuntime
        fake=ManagedBoundary();self.native(fake);published=[]
        def publish(frame,*,preview):published.append((frame,preview))
        with FacialRuntime.open(CANDIDATE,swap_halves='query-uvc',capture_backend='v4l2',configure_facial_sensor=True,
                                version='both',publisher=publish,publish_preview=True) as runtime:
            self.assertTrue(runtime.swap_halves);result=runtime.step_device_monotonic()
            self.assertEqual([(f.frame,f.time) for f in result],[(1,10000),(1,10000)])
            self.assertEqual([len(preview) for _,preview in published],[320000,320000])
        self.assertEqual(fake.starts,[(42,5)]);self.assertEqual(fake.closes,[42])

    def test_preflight_rejects_incompatible_backend_and_callbacks_before_open(self):
        fake=ManagedBoundary();self.native(fake)
        with self.assertRaisesRegex(ValueError,'Native UVC requires'):FacialV4L2Capture(CANDIDATE,io_backend='python')
        with self.assertRaisesRegex(ValueError,'Python callback'):FacialV4L2Capture(CANDIDATE,packing_query=lambda fd:False)
        with self.assertRaises(ValueError):FacialV4L2Capture(CANDIDATE,query_facial_packing=1)
        self.assertEqual(fake.opens,[])
        from sranipal_linux.lip_service_cli import parser,run
        args=parser().parse_args(['--node','auto','--capture-backend','v4l2','--packing','native','--version','both','--timestamp','host-monotonic'])
        with patch.dict(os.environ,SRANIPAL_LINUX_V4L2='python'):
            with self.assertRaisesRegex(ValueError,'Native UVC requires'):run(args,discover=lambda:self.fail('discovery before preflight'))
        with patch('sranipal_linux.rust_uvc.library',side_effect=RuntimeError('missing native control ABI')):
            with self.assertRaisesRegex(RuntimeError,'missing native control ABI'):run(args,discover=lambda:self.fail('discovery before preflight'))

    def test_selector_default_is_independent_of_capture_and_numerics(self):
        with patch.dict(os.environ,SRANIPAL_LINUX_UVC='python',SRANIPAL_LINUX_V4L2='rust',SRANIPAL_LINUX_LIP_NUMERICS='rust'):
            self.assertEqual(uvc_backend(),'python')
        with self.assertRaises(ValueError):uvc_backend('auto')

if __name__=='__main__':unittest.main()
