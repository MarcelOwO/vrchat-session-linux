"""Offline conformance and fake-boundary integration; never open a real HID."""
import ctypes as C
import errno
import gc
import os
from pathlib import Path
import random
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from sranipal_linux import eye_hid as codec,hid_descriptor as descriptor
from sranipal_linux.rust_hid import library,transform
from sranipal_linux.rust_hid_io import RustLinuxHid,_status
from sranipal_linux.rust_usb_io import Response
from sranipal_linux.hid_control import LinuxHid,HidDisconnected
from sranipal_linux.hid_backend import hid_backend

DESC=bytes.fromhex('0600ff0901a10185047508953fb102c0')
STATUS=b'\x03\xd0\x2c'+bytes(58)+b'\x01\x12\x34'

class HidCodecTests(unittest.TestCase):
    def test_eye_information_get_through_native_driver_abi(self):
        from sranipal_linux.rust_library import default_library
        tests = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'eye-info'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                            '-Wl,--export-dynamic', '-I', str(tests.parent/'rust/include'),
                            str(tests/'native_hid_eye_info_mock.c'), str(default_library()),
                            '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    def test_random_crc_keepalive_and_all_predictor_values(self):
        rng=random.Random(0x2978)
        for n in range(512):
            serial=bytes(rng.randrange(1,256) for _ in range(1+n%1024));nonce=rng.randbytes(2)
            report=STATUS[:61]+bytes([n%256])+nonce
            self.assertEqual(codec.parse_status(report,backend='python'),codec.parse_status(report,backend='rust'))
            self.assertEqual(codec.challenge_crc(serial,nonce,backend='python'),codec.challenge_crc(serial,nonce,backend='rust'))
            self.assertEqual(codec.build_keepalive(serial,report,backend='python'),codec.build_keepalive(serial,report,backend='rust'))
        for value in range(256):self.assertEqual(codec.build_tracking_status(value,backend='python'),codec.build_tracking_status(value,backend='rust'))
        self.assertEqual(codec.build_status_request(backend='python'),codec.build_status_request(backend='rust'))

    def test_descriptor_mutations_and_generated_scopes(self):
        rng=random.Random(0x04ff00)
        corpus=[b'',DESC,bytes.fromhex('0600ffa405010901a101c0b40901a101c0'),bytes.fromhex('0b010000ffa101c0'),
                bytes.fromhex('0600ff0901a10185010901150026ff007508953f818285010901918285020902150026ff007508953f818285020902918285030900150026ff007508953f818285040900b182c0')]
        for _ in range(3000):
            raw=bytearray(DESC)
            for _ in range(rng.randrange(1,5)):
                pos=rng.randrange(len(raw)+1)
                if pos==len(raw):raw.extend(rng.randbytes(rng.randrange(1,10)))
                else:raw[pos]=rng.randrange(256)
            corpus.append(bytes(raw))
        corpus.extend(rng.randbytes(rng.randrange(128)) for _ in range(2000))
        for count in range(70):
            for flags in (0,1,2,3,0x82):corpus.append(bytes.fromhex('0600ff0901a1018504750895')+bytes([count,0xb1,flags,0xc0]))
        for raw in corpus:
            for function in (descriptor.top_level_usages,descriptor.has_tracking_status_report):
                def result(backend):
                    try:return True,function(raw,backend=backend)
                    except descriptor.HidDescriptorError:return False,None
                self.assertEqual(result('python'),result('rust'),(function.__name__,raw.hex()))

    def test_invalid_codec_inputs_and_descriptor_limits(self):
        for serial,nonce in [(b'',b'12'),(b'a\0',b'12'),(b'a'*1025,b'12'),(b'a',b'1')]:
            for backend in ('python','rust'):
                with self.assertRaises(ValueError):codec.challenge_crc(serial,nonce,backend=backend)
        for function,args in [(codec.parse_status,(bytearray(STATUS),)),(codec.build_keepalive,(bytearray(b'a'),STATUS))]:
            with self.assertRaises(TypeError):function(*args,backend='rust')
        with self.assertRaises(descriptor.HidDescriptorError):descriptor.top_level_usages(bytes(4097),backend='rust')
        with self.assertRaises(ValueError):codec.build_tracking_status(True,backend='rust')

    def test_codec_aliasing_capacity_and_pointer_validation(self):
        lib=library();output=C.create_string_buffer(128);C.memmove(output,STATUS,64);response=Response()
        self.assertEqual(lib.srl_hid_transform(1,0,output,64,output,128,C.byref(response)),0)
        self.assertEqual(output.raw[:3],b'\x01\x12\x34')
        original=output.raw;response=Response(7,8,9,10);saved=bytes(response)
        for action,data,capacity in [(4,b'',63),(1,b'bad',128),(6,b'\xc0',128)]:
            self.assertNotEqual(lib.srl_hid_transform(action,0,C.c_char_p(data),len(data),output,capacity,C.byref(response)),0)
            self.assertEqual(output.raw,original);self.assertEqual(bytes(response),saved)
        self.assertEqual(lib.srl_hid_transform(4,0,None,0,output,128,C.cast(output,C.POINTER(Response))),1)
        self.assertEqual(output.raw,original)

    def test_hid_ioctl_values_and_response_match_kernel_headers(self):
        source='''
#include <linux/hidraw.h>
#include <sys/ioctl.h>
#include <stdio.h>
#include "sranipal_hid.h"
int main(void){printf("%lu %lu %lu %lu %lu %zu %zu %zu",(unsigned long)HIDIOCGRDESCSIZE,
(unsigned long)HIDIOCGRDESC,(unsigned long)HIDIOCGRAWINFO,(unsigned long)HIDIOCSFEATURE(64),
(unsigned long)HIDIOCGRAWUNIQ(256),sizeof(struct hidraw_devinfo),sizeof(struct hidraw_report_descriptor),sizeof(srl_usb_io_response));return 0;}
'''
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'abi.c';path.write_text(source);binary=Path(directory)/'abi'
            subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-I',str(Path(__file__).resolve().parents[1]/'rust/include'),str(path),'-o',str(binary)],check=True,capture_output=True)
            values=list(map(int,subprocess.check_output([str(binary)],text=True).split()))
        self.assertEqual(list(struct.unpack('<5Q',transform(9)[1])),values[:5])
        self.assertEqual(values[5:],[8,4100,C.sizeof(Response)])


class FakeLibrary:
    def __init__(self):self.opens=[];self.calls=[];self.closed=[];self.reads=[STATUS,None];self.close_error=0;self.send=None
    def srl_hid_open(self,node,length,writable,response):
        self.opens.append((C.string_at(node,length),writable));C.cast(response,C.POINTER(Response))[0]=Response(value=123);return 0
    def srl_hid_close(self,handle,response):
        self.closed.append(handle);C.cast(response,C.POINTER(Response))[0]=Response(errno=self.close_error);return 12 if self.close_error else 0
    def srl_hid_call(self,handle,op,deadline,data,length,output,capacity,response):
        data=C.string_at(data,length);self.calls.append((handle,op,deadline,data,capacity));answer=Response();raw=b''
        if op==1:raw=DESC
        elif op==4:raw=b'unit-A'
        elif op==6:
            raw=self.reads.pop(0) if self.reads else None;answer.flags=int(raw is not None);raw=raw or b''
        elif op==7 and self.send:self.send(data)
        answer.written=len(raw);C.memmove(output,raw,len(raw));C.cast(response,C.POINTER(Response))[0]=answer;return 0


class HidAdapterTests(unittest.TestCase):
    def make(self,fake):
        with patch('sranipal_linux.rust_hid_io.library',return_value=fake):return LinuxHid('/dev/hidraw7',writable=True,io_backend='rust')
    def test_native_factory_pins_owner_and_forwards_device_checks(self):
        fake=FakeLibrary();device=self.make(fake);self.addCleanup(device.close)
        self.assertIsInstance(device,RustLinuxHid);self.assertEqual(fake.opens,[(b'/dev/hidraw7',1)])
        with patch.dict(os.environ,SRANIPAL_LINUX_HID='python'):
            self.assertEqual(device._report_descriptor(),DESC);device.require_status_usage();device.require_tracking_status_report()
            self.assertEqual(device.serial_bytes(),b'unit-A');device.require_usb_port('1-2.3',sysfs=Path('/fixture'))
            self.assertEqual(fake.calls[-1][3],b'1-2.3\0/fixture')
            self.assertEqual(device.read(12),STATUS);self.assertIsNone(device.read(12))
            packet=codec.build_status_request(backend='python');device.send_feature(packet)
            self.assertEqual(fake.calls[-1][3],packet)
        device.close();device.close();self.assertEqual(fake.closed,[123])
        with self.assertRaises(RuntimeError):device.read(12)

    def test_close_errors_retire_handle_and_finalizer_runs_once(self):
        fake=FakeLibrary();device=self.make(fake);fake.close_error=errno.EINTR
        with self.assertRaises(InterruptedError):device.close()
        device.close();del device;gc.collect();self.assertEqual(fake.closed,[123])
        fake=FakeLibrary();device=self.make(fake);del device;gc.collect();self.assertEqual(fake.closed,[123])

    def test_keepalive_waits_for_blocked_feature_before_owned_close(self):
        from sranipal_linux.hid_keepalive import HidKeepaliveWorker,KeepaliveState
        entered,release,closed=(threading.Event() for _ in range(3));fake=FakeLibrary()
        def send(_):entered.set();release.wait(2);self.assertFalse(closed.is_set())
        fake.send=send;device=self.make(fake)
        original=device.close
        def close():original();closed.set()
        device.close=close
        worker=HidKeepaliveWorker(device,b'unit-A',request_status=True,own_transport=True);worker.start()
        try:
            self.assertTrue(entered.wait(1))
            with self.assertRaises(TimeoutError):worker.stop(.01)
            self.assertFalse(fake.closed)
        finally:release.set();self.assertTrue(closed.wait(1));worker.stop()
        self.assertEqual(worker.state,KeepaliveState.STOPPED);self.assertEqual(fake.closed,[123])
        self.assertEqual([call[1] for call in fake.calls],[7])

    def test_codec_selection_does_not_enable_physical_hid(self):
        with patch.dict(os.environ,SRANIPAL_LINUX_WIRE='rust',SRANIPAL_LINUX_HID='python'):
            self.assertEqual(hid_backend(),'python')
        with patch('sranipal_linux.rust_hid_io.library',side_effect=RuntimeError('missing HID symbols')),patch(
                'sranipal_linux.hid_control.os.open') as opened:
            with self.assertRaisesRegex(RuntimeError,'missing HID symbols'):LinuxHid('/dev/hidraw7',io_backend='rust')
            opened.assert_not_called()
        with self.assertRaises(ValueError):hid_backend('auto')

    def test_error_types_and_no_device_abi_checks(self):
        from sranipal_linux.rust_hid_io import library as io_library
        response=Response(errno=errno.ENODEV)
        with self.assertRaises(HidDisconnected):_status(17,response)
        try:_status(12,response)
        except OSError as e:self.assertNotIsInstance(e,HidDisconnected)
        lib=io_library();response=Response(1,2,3,4);output=C.create_string_buffer(b'X'*4096,4096)
        saved=bytes(response)
        self.assertEqual(lib.srl_hid_call(999,6,12,None,0,output,4095,C.byref(response)),1)
        self.assertEqual(lib.srl_hid_call(999,6,12,None,0,output,4096,C.byref(response)),5)
        self.assertEqual(bytes(response),saved);self.assertEqual(output.raw,b'X'*4096)
        for node in (b'/dev/null',b'/dev/hidraw',b'/dev/hidraw7\0'):
            self.assertEqual(lib.srl_hid_open(node,len(node),1,C.byref(response)),10)
        self.assertEqual(lib.srl_hid_close(999,C.byref(response)),0)

    def test_cli_preflights_hid_before_opening_any_transport(self):
        from sranipal_linux.eye_service_cli import parser,run
        args=parser().parse_args(['--device','/dev/bus/usb/001/002','--channel','0','--info-method','read',
            '--response-profile','platform-service','--clock-method','ctrl1','--sync-interval','5',
            '--duration','1','--association','wearable-only','--hid-node','/dev/hidraw7'])
        with patch.dict(os.environ,SRANIPAL_LINUX_HID='rust',SRANIPAL_LINUX_WIRE='python'),patch(
                'sranipal_linux.rust_hid_io.library',side_effect=RuntimeError('missing HID symbols')),patch(
                'sranipal_linux.hid_control.LinuxHid') as opened:
            with self.assertRaisesRegex(RuntimeError,'missing HID symbols'):
                run(args,transport_factory=lambda *a,**k:self.fail('opened eye transport'))
            opened.assert_not_called()


if __name__=='__main__':unittest.main()
