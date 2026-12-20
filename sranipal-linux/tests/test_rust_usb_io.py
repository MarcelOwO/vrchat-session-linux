"""Native ABI and adapter checks; never open or command a physical USB device."""
import ctypes as C
import errno
import gc
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from sranipal_linux.rust_usb_io import Response, RustLinuxEyeUsb, library, _status
from sranipal_linux.usb_backend import usb_backend
from sranipal_linux.usb_transport import (LinuxEyeUsb, UsbDeadlineExpired, LegacyClockNotSubmitted,
    PartialWriteError, EyeUsbDisconnected, EyeUsbNodeMissing, EyeUsbNodePermissionDenied)


class FakeLibrary:
    """Only the Python-to-C boundary is faked here; Rust driver tests fake Kernel."""
    def __init__(self):
        self.opens = []; self.calls = []; self.closes = []; self.flags = 1; self.raw = b'abc'
    def srl_usb_io_open(self, profile, node, node_len, topology, topology_len, response):
        self.opens.append((profile, C.string_at(node, node_len), C.string_at(topology, topology_len)))
        C.cast(response, C.POINTER(Response))[0] = Response(value=123)
        return 0
    def srl_usb_io_close(self, handle):
        self.closes.append(handle); return 0
    def srl_usb_io_call(self, handle, op, option, deadline, data, length, output, capacity, response):
        self.calls.append((handle, op, option, deadline, C.string_at(data, length), capacity))
        result = Response()
        if op == 0:
            result.flags = 3; raw = struct.pack('<4I3Q', 2, 3, 1, 1, 5, 99, 2)
        elif op in (12, 13):
            raw = struct.pack('<3Q', 10_000, 10_100, 1000 if op == 12 else 2000)
        elif op == 9:
            result.flags = self.flags; raw = self.raw if self.flags else b''
        else:
            raw = b''; result.value = {3: 7654321, 4: 4321, 5: 3, 8: 1, 10: length}.get(op, 0)
        result.written = len(raw)
        C.memmove(output, raw, len(raw)); C.cast(response, C.POINTER(Response))[0] = result
        return 0


class NativeUsbAbiTests(unittest.TestCase):
    def test_kernel_layout_and_public_response_match_c_headers(self):
        source = r'''
#include <linux/usbdevice_fs.h>
#include <sys/ioctl.h>
#include <stddef.h>
#include <stdio.h>
#include "sranipal_usb_io.h"
int main(void) {
    printf("%zu %zu %zu %zu %zu %zu %zu %zu ",
        sizeof(struct usbdevfs_ctrltransfer), offsetof(struct usbdevfs_ctrltransfer,data),
        sizeof(struct usbdevfs_bulktransfer), sizeof(struct usbdevfs_urb),
        offsetof(struct usbdevfs_urb,status), offsetof(struct usbdevfs_urb,buffer),
        offsetof(struct usbdevfs_urb,actual_length), offsetof(struct usbdevfs_urb,usercontext));
    printf("%lu %lu %lu %lu %lu %lu %lu %lu ",
        (unsigned long)USBDEVFS_CONTROL,(unsigned long)USBDEVFS_BULK,
        (unsigned long)USBDEVFS_CLAIMINTERFACE,(unsigned long)USBDEVFS_RELEASEINTERFACE,
        (unsigned long)USBDEVFS_CONNINFO_EX(24),(unsigned long)USBDEVFS_SUBMITURB,
        (unsigned long)USBDEVFS_DISCARDURB,(unsigned long)USBDEVFS_REAPURBNDELAY);
    printf("%zu %zu %zu",sizeof(srl_usb_io_response),offsetof(srl_usb_io_response,value),
        offsetof(srl_usb_io_response,written));
    return 0;
}'''
        with tempfile.TemporaryDirectory() as directory:
            c = Path(directory)/'layout.c'; binary = Path(directory)/'layout'
            c.write_text(source)
            subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-I',
                str(Path(__file__).resolve().parents[1]/'rust/include'),str(c),'-o',str(binary)],check=True,capture_output=True)
            expected = list(map(int,subprocess.check_output([str(binary)],text=True).split()))
        output = C.create_string_buffer(128); response = Response()
        self.assertEqual(library().srl_usb_io_call(0,11,0,0,None,0,output,128,C.byref(response)),0)
        self.assertEqual(response.written,128)
        self.assertEqual(list(struct.unpack('<16Q',output.raw)),expected[:16])
        self.assertEqual([C.sizeof(Response),Response.value.offset,Response.written.offset],expected[16:])

    def test_bad_pointer_capacity_and_closed_handle_preserve_outputs(self):
        lib = library(); output = C.create_string_buffer(b'X'*128,128); response = Response(1,2,3,4)
        original = bytes(response)
        for handle,op,option,capacity,expected in [(0,11,0,127,1),(999,0,0,128,5),
                (999,9,0,128,1),(999,9,129,128,1),(999,6,12,128,1),
                (999,12,0,23,1),(999,13,1,24,1),(999,12,0,24,5),(999,13,0,24,5)]:
            self.assertEqual(lib.srl_usb_io_call(handle,op,option,1,None,0,output,capacity,C.byref(response)),expected)
            self.assertEqual(output.raw,b'X'*128); self.assertEqual(bytes(response),original)
        self.assertEqual(lib.srl_usb_io_call(0,11,0,0,None,0,output,128,C.cast(output,C.POINTER(Response))),1)
        self.assertEqual(output.raw,b'X'*128)
        self.assertEqual(lib.srl_usb_io_close(999),0)
        self.assertEqual(lib.srl_usb_io_close(999),0)

    def test_open_rejects_paths_and_abi_before_any_device_access(self):
        lib = library()
        for node in (b'/dev/null',b'/dev/bus/usb/1/002',b'/dev/bus/usb/001/002\0'):
            response = Response()
            self.assertEqual(lib.srl_usb_io_open(2,node,len(node),None,0,C.byref(response)),10)
            self.assertEqual((response.value,response.errno),(0,0))
        output = C.create_string_buffer(64); response = C.cast(output,C.POINTER(Response))
        self.assertEqual(lib.srl_usb_io_open(2,output,64,None,0,response),1)
        self.assertEqual(lib.srl_usb_io_open(3,b'/dev/null',9,None,0,response),1)


class NativeUsbAdapterTests(unittest.TestCase):
    def test_selection_is_independent_from_wire_and_pins_live_owner(self):
        fake = FakeLibrary()
        with patch.dict(os.environ,SRANIPAL_LINUX_USB='python',SRANIPAL_LINUX_WIRE='rust'):
            self.assertEqual(usb_backend(),'python')
        with patch('sranipal_linux.rust_usb_io.library',return_value=fake),patch.dict(os.environ,SRANIPAL_LINUX_USB='rust'):
            device = LinuxEyeUsb('/dev/bus/usb/001/002',response_profile='platform-service',expected_topology='2-3.4',backend='python')
        self.addCleanup(device.close)
        self.assertIsInstance(device,RustLinuxEyeUsb); self.assertEqual(device.io_backend,'rust')
        self.assertEqual(fake.opens,[(2,b'/dev/bus/usb/001/002',b'2-3.4')])
        with patch.dict(os.environ,SRANIPAL_LINUX_USB='python'):
            self.assertEqual(device.read(12),b'abc')
        self.assertEqual(fake.calls[-1],(123,9,16384,12,b'',16384))
        device.close(); device.close(); self.assertEqual(fake.closes,[123])
        self.assertIsNone(device.input_queue_status)
        with self.assertRaises(RuntimeError): device.read(12)

    def test_adapter_forwards_clocks_channels_writes_and_queue_counters(self):
        fake = FakeLibrary()
        with patch('sranipal_linux.rust_usb_io.library',return_value=fake):
            device = LinuxEyeUsb('/dev/bus/usb/001/002',io_backend='rust',backend='python')
        self.addCleanup(device.close)
        self.assertEqual(device.read_tracker_clock_ctrl1(12),7654321)
        self.assertEqual(device.read_tracker_clock_legacy(12),4321)
        self.assertEqual(device.probe_clock_method(12),'ctrl1')
        self.assertEqual(device.next_unused_channel(),1)
        device.open_channel(0,12); device.close_channel(0,12)
        self.assertEqual(device.write(b'hello',12),5)
        self.assertEqual(fake.calls[-1],(123,10,0,12,b'hello',0))
        self.assertEqual(device.input_queue_status,dict(depth=4,transfer_bytes=16384,transfers_received=5,bytes_received=99,poll_timeouts=2))
        fake.raw=b''; self.assertEqual(device.read(12),b'')
        fake.flags=0; self.assertIsNone(device.read(12))

    def test_service_uses_timed_native_usb_exchanges_with_the_system_clock(self):
        from types import SimpleNamespace
        from sranipal_linux.eye_service import EyeService
        from sranipal_linux.eye_session import EyeSession, SessionState

        for method, op, device_time in [('ctrl1', 12, 1000), ('legacy', 13, 2000)]:
            with self.subTest(method=method):
                fake = FakeLibrary()
                with patch('sranipal_linux.rust_usb_io.library', return_value=fake):
                    device = LinuxEyeUsb('/dev/bus/usb/001/002', io_backend='rust', backend='python')
                self.addCleanup(device.close)
                link = SimpleNamespace(transport=device, close=device.close, wire_backend='rust')
                session = EyeSession(link, response_profile='platform-service', streams=(0x505,))
                session.state = SessionState.STREAMING
                with patch.dict(os.environ, SRANIPAL_LINUX_EYE_CLOCK='rust'):
                    service = EyeService(session, clock_method=method, association='wearable-only',
                                         publisher=lambda _:None, sync_interval=1)
                self.addCleanup(service.close)
                self.assertTrue(service.native_usb_clock_sample)
                service._sync_if_due(12)
                self.assertEqual(fake.calls, [(123, op, 0, 12, b'', 24)])
                self.assertEqual(session.time_sync.offset, 10_050 - device_time)
                with patch.object(session.time_sync, '_snapshot', side_effect=AssertionError('copied clock history')):
                    self.assertEqual(service._measurement_clock_gate(), 'allow')
                    service.max_clock_age = .000001
                    self.assertEqual(service._measurement_clock_gate(), 'stale')
                # A timeout after a submitted legacy OUT cannot be retried as a
                # missing ctrl1 measurement. In either case retain the old sample.
                service.next_sync = None
                with patch.object(device, 'read_tracker_clock_sample', side_effect=OSError(errno.ETIMEDOUT, 'timeout')):
                    if method == 'legacy':
                        with self.assertRaises(OSError):
                            service._sync_if_due(12)
                    else:
                        service._sync_if_due(12)
                        self.assertEqual(service.rejected_sync_samples, 1)
                self.assertEqual(session.time_sync.offset, 10_050 - device_time)

    def test_clock_selector_fails_before_discovery(self):
        from sranipal_linux.eye_service_cli import parser, run
        args = parser().parse_args(['--device','auto','--channel','0','--info-method','read',
            '--response-profile','platform-service','--clock-method','ctrl1','--sync-interval','5'])
        with patch.dict(os.environ, SRANIPAL_LINUX_EYE_CLOCK='unknown'), patch(
                'sranipal_linux.eye_discovery.discover_eye_usb') as discovery:
            with self.assertRaisesRegex(ValueError, 'SRANIPAL_LINUX_EYE_CLOCK'):
                run(args)
            discovery.assert_not_called()

    def test_adapter_input_validation_and_finalizer(self):
        fake = FakeLibrary()
        with patch('sranipal_linux.rust_usb_io.library',return_value=fake):
            with self.assertRaises(ValueError):LinuxEyeUsb('/dev/bus/usb/001/002',io_backend='rust',clock=lambda:0)
            self.assertFalse(fake.opens)
            device = LinuxEyeUsb('/dev/bus/usb/001/002',io_backend='rust',backend='python')
        for deadline in (True,float('nan'),float('inf')):
            with self.assertRaises(ValueError):device.read(deadline)
        for bound in (True,0,1048577):
            with self.assertRaises(ValueError):device.read(12,max_bytes=bound)
        with self.assertRaises(ValueError):device.open_channel(True,12)
        with self.assertRaises(ValueError):device.write(bytearray(b'x'),12)
        self.assertFalse(fake.calls)
        del device; gc.collect(); self.assertEqual(fake.closes,[123])

    def test_missing_library_fails_before_python_device_open(self):
        with patch('sranipal_linux.rust_usb_io.library',side_effect=RuntimeError('missing USB symbols')),patch(
                'sranipal_linux.usb_transport.os.open') as opened:
            with self.assertRaisesRegex(RuntimeError,'missing USB symbols'):
                LinuxEyeUsb('/dev/bus/usb/001/002',io_backend='rust')
            opened.assert_not_called()
        with self.assertRaises(ValueError):usb_backend('auto')

    def test_service_preflights_before_transport_or_pipeline_start(self):
        from sranipal_linux.eye_service_cli import parser,run
        args = parser().parse_args(['--device','/dev/bus/usb/001/002','--association','wearable-only',
            '--channel','0','--info-method','read','--response-profile','platform-service',
            '--clock-method','ctrl1','--sync-interval','5','--duration','1'])
        with patch.dict(os.environ,SRANIPAL_LINUX_USB='rust'),patch(
                'sranipal_linux.rust_usb_io.library',side_effect=RuntimeError('missing USB symbols')),patch(
                'sranipal_linux.usb_transport.os.open') as opened:
            with self.assertRaisesRegex(RuntimeError,'missing USB symbols'):
                run(args,transport_factory=lambda *a,**k:self.fail('opened a transport'),
                    pipeline_factory=lambda:self.fail('started pipeline'))
            opened.assert_not_called()

    def test_error_categories_keep_uncertain_out_separate_from_disconnect(self):
        response = Response(errno=errno.ENODEV)
        for status,error in [(12,OSError),(13,UsbDeadlineExpired),(14,LegacyClockNotSubmitted),
                (15,PartialWriteError),(17,EyeUsbDisconnected),(18,EyeUsbNodeMissing),(19,EyeUsbNodePermissionDenied)]:
            with self.assertRaises(error):_status(status,response)
        try:_status(12,response)
        except OSError as error:self.assertNotIsInstance(error,EyeUsbDisconnected)
        response.errno=errno.ETIMEDOUT
        with self.assertRaises(TimeoutError):_status(12,response)


if __name__=='__main__':unittest.main()
