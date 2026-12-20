import ctypes as C
import gc
import os
import struct
import unittest
from unittest.mock import patch
import weakref
from sranipal_linux.usb_startup import UsbStartup
from sranipal_linux.eye_device_info import parse_device_info
from sranipal_linux.rust_usb import library
from sranipal_linux.usb_records import validate_descriptor,connection_topology
from test_eye_device_info import GOOD,response

class RustUsbTests(unittest.TestCase):
    def state(self):
        s=UsbStartup(backend='rust');self.addCleanup(s.close);return s

    def test_uncertain_operations_cannot_be_repeated_or_recycled(self):
        s=self.state();s.begin_query()
        with self.assertRaises(RuntimeError):s.begin_query()
        s.complete_query();s.begin_probe()
        with self.assertRaises(RuntimeError):s.begin_probe()
        s.complete_probe('ctrl1');s.begin_channel(0,True)
        self.assertEqual(s.next_unused(),1)
        with self.assertRaises(RuntimeError):s.complete_channel(0,False)
        with self.assertRaises(RuntimeError):s.begin_channel(0,True)
        s.complete_channel(0,True);self.assertTrue(s.has_open)
        s.begin_channel(0,False);self.assertFalse(s.has_open);self.assertEqual(s.next_unused(),1)
        s.complete_channel(0,False);self.assertEqual(s.next_unused(),0)

    def test_queries_cannot_cross_open_or_uncertain_channels(self):
        s=self.state();s.begin_channel(0,True)
        for fn in (s.query_check,s.begin_query,s.begin_probe):
            with self.assertRaises(RuntimeError):fn()
        for i in range(1,12):s.begin_channel(i,True)
        with self.assertRaises(RuntimeError):s.next_unused()
        self.assertEqual(s.snapshot()[3],0xfff)

    def test_capacity_and_bad_transitions_do_not_mutate_state(self):
        s=self.state();out=C.create_string_buffer(b'x'*20);written=C.c_size_t(999)
        self.assertEqual(library().srl_usb_startup(s._handle,2,0,0,out,19,C.byref(written)),1)
        self.assertEqual(s.snapshot(),(0,0,0,0));self.assertEqual(written.value,999);self.assertEqual(out.raw,b'x'*20+b'\0')
        s.begin_channel(1,True)
        for action,channel,option,status in ((7,1,1,16),(8,1,0,16),(7,12,1,17),(7,0,2,10)):
            before=s.snapshot()
            self.assertEqual(library().srl_usb_startup(s._handle,action,channel,option,out,20,C.byref(written)),status)
            self.assertEqual(s.snapshot(),before);self.assertEqual(written.value,999)

    def test_closed_wrong_kind_and_finalization(self):
        from sranipal_linux.rust_wire import library as wire_library
        s=self.state();handle=s._handle;s.close();s.close()
        with self.assertRaises(RuntimeError):s.query_check()
        self.assertEqual(wire_library().srl_wire_close(handle),5)
        other=UsbStartup(backend='rust');handle=other._handle;ref=weakref.ref(other);del other;gc.collect()
        self.assertIsNone(ref());self.assertEqual(wire_library().srl_wire_close(handle),5)
        handle=C.c_uint64();self.assertEqual(wire_library().srl_wire_create(1,0,C.byref(handle)),0)
        try:
            out=C.create_string_buffer(20);written=C.c_size_t()
            self.assertEqual(library().srl_usb_startup(handle.value,0,0,0,out,20,C.byref(written)),5)
        finally:wire_library().srl_wire_close(handle.value)

    def test_profile_rules_and_declared_length(self):
        known=GOOD+b'/fw/upgradeprotocolversion=type=1\r\n'
        data=response(known+b'/vendor/data=\xff\n')+b'ignored\xff'
        parsed=parse_device_info(data,response_profile='platform-service',backend='rust')
        self.assertEqual(parsed['/fw/upgradeprotocolversion'],'type=1')
        with self.assertRaises(ValueError):parse_device_info(data,backend='rust')
        for separator in (b'\n',b'\r',b'\r\n',b'\v',b'\f',b'\x1c',b'\x1d',b'\x1e'):
            self.assertEqual(parse_device_info(response(GOOD.replace(b'\n',separator)),backend='rust'),parse_device_info(response(GOOD),backend='python'))
        for bad in (response(GOOD+b'/hw/platformtype=VR4U2P2\n'),response(GOOD+b'/fw/upgradeprotocolversion=\0bad\n'),response(GOOD)[:-1]):
            with self.assertRaises(ValueError):parse_device_info(bad,response_profile='platform-service',backend='rust')

    def test_c_codec_aliasing_and_invalid_buffers(self):
        data=response(GOOD);output=C.create_string_buffer(4096);C.memmove(output,data,len(data));written=C.c_size_t(999)
        self.assertEqual(library().srl_usb_transform(1,2,output,len(data),output,4096,C.byref(written)),0)
        self.assertEqual(struct.unpack_from('<I',output.raw)[0],3)
        before=output.raw;written.value=999
        self.assertEqual(library().srl_usb_transform(1,2,C.c_char_p(data),len(data),output,1,C.byref(written)),1)
        self.assertEqual(output.raw,before);self.assertEqual(written.value,999)
        self.assertEqual(library().srl_usb_transform(1,2,C.c_char_p(data),len(data),output,4096,C.cast(output,C.POINTER(C.c_size_t))),1)
        self.assertEqual(output.raw,before)

    def test_native_identity_and_topology_reject_unsafe_records(self):
        good=bytearray(18);good[:2]=b'\x12\x01';struct.pack_into('<HH',good,8,0x2104,0x020f)
        validate_descriptor(bytes(good),backend='rust');good[8]=0
        with self.assertRaises(ValueError):validate_descriptor(bytes(good),backend='rust')
        data=struct.pack('<IIIIB7s',24,1,2,3,2,b'\x02\x04')
        self.assertEqual(connection_topology(data,backend='rust'),'1-2.4')
        for bad in (data[:-1],struct.pack('<IIIIB7s',18,1,2,3,2,b'\x02\x04'),struct.pack('<IIIIB7s',24,1,2,3,2,b'\x02\0')):
            with self.assertRaises(ValueError):connection_topology(bad,backend='rust')

    def test_transport_pins_native_state_and_parser_and_releases_handle(self):
        from test_usb_transport import UsbTransportTests
        from sranipal_linux.usb_transport import LinuxEyeUsb
        fixture=UsbTransportTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        with patch.dict(os.environ,{'SRANIPAL_LINUX_WIRE':'rust'}):
            device=LinuxEyeUsb('/dev/bus/usb/001/002',clock=lambda:0,response_profile='platform-service')
        state=device._startup;self.addCleanup(device.close)
        with patch.dict(os.environ,{'SRANIPAL_LINUX_WIRE':'python'}),patch(
                'sranipal_linux.eye_device_info._platform_properties',side_effect=AssertionError('Python parser ran')):
            self.assertEqual(device.query_device_info(1)['/hw/platformtype'],'VR4U2P2')
            self.assertEqual(device.probe_clock_method(1),'ctrl1')
        self.assertEqual(state.backend,'rust');device.close();self.assertTrue(state.closed)
        self.assertEqual(fixture.closed,[17])

    def test_missing_native_symbols_fail_before_device_open(self):
        from sranipal_linux.usb_transport import LinuxEyeUsb
        with patch('sranipal_linux.rust_usb.library',side_effect=RuntimeError('missing native USB')),patch(
                'sranipal_linux.usb_transport.os.open') as opened:
            with self.assertRaisesRegex(RuntimeError,'missing native USB'):LinuxEyeUsb('/dev/bus/usb/001/001',backend='rust')
            opened.assert_not_called()
