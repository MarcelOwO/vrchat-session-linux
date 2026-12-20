from sranipal_linux.usb_transport import USBDEVFS_CONNINFO_EX
import ctypes as C
import errno
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from sranipal_linux.usb_transport import LinuxEyeUsb,BulkTransfer,ControlTransfer,PartialWriteError,USBDEVFS_CONTROL,USBDEVFS_BULK,USBDEVFS_CLAIMINTERFACE,USBDEVFS_RELEASEINTERFACE

class UsbTransportTests(unittest.TestCase):
    def setUp(self):
        self.device_info_suffix = b''
        self.calls=[];self.closed=[];self.now=0;self.short=False;self.timeout=False;self.legacy_short_at=None;self.control_fail=False;self.clock_error=None
        descriptor=bytearray(18);descriptor[:2]=b'\x12\x01';struct.pack_into('<HH',descriptor,8,0x2104,0x020f)
        self.descriptor=bytes(descriptor)
        self.patches=[patch('sranipal_linux.usb_transport.os.open',return_value=17),
                      patch('sranipal_linux.usb_transport.os.fstat',return_value=SimpleNamespace(st_mode=stat.S_IFCHR,st_rdev=189<<8)),
                      patch('sranipal_linux.usb_transport.os.read',side_effect=lambda *_:self.descriptor),
                      patch('sranipal_linux.usb_transport.os.close',side_effect=self.closed.append),
                      patch('sranipal_linux.usb_transport.fcntl.ioctl',side_effect=self.ioctl)]
        for mock in self.patches:mock.start();self.addCleanup(mock.stop)

    def ioctl(self,fd,request,arg,*_):
        self.calls.append(request)
        if request==USBDEVFS_CONTROL:
            transfer=ControlTransfer.from_buffer_copy(arg)
            if (transfer.request_type,transfer.request)==(0x41,0x30):
                self.assertEqual((transfer.value,transfer.index,transfer.length),(0,0,24))
                self.assertEqual(C.string_at(transfer.data,24),struct.pack('<6I',1,0,1,4,0,0))
                if self.control_fail:raise OSError(errno.EIO,'mock failure')
                return 23 if self.short else 24
            if transfer.request in (0x41,0x42):
                self.assertEqual((transfer.request_type,transfer.index,transfer.length),(0x41,0,0))
                if self.control_fail:raise OSError(errno.EIO,'mock failure')
                return 0
            if transfer.request==0x45:
                self.assertEqual((transfer.value,transfer.index,transfer.length),(1,0,22))
                if transfer.request_type==0x41:
                    self.assertEqual(C.string_at(transfer.data,22),struct.pack('<II',0,1)+bytes(14))
                    return 21 if self.legacy_short_at=='out' else 22
                self.assertEqual(transfer.request_type,0xc1)
                data=bytearray(22);struct.pack_into('<II',data,12,123,456)
                C.memmove(transfer.data,bytes(data),22)
                return 21 if self.legacy_short_at=='in' else 22
            if transfer.request==0x46:
                self.assertEqual((transfer.request_type,transfer.value,transfer.index,transfer.length),(0xc1,1,0,8))
                if self.clock_error is not None:raise OSError(self.clock_error,'mock clock error')
                data=struct.pack('<Q',0x123456789abcdef0)
                C.memmove(transfer.data,data,8);return 7 if self.short else 8
            self.assertEqual((transfer.request_type,transfer.request,transfer.value,transfer.index,transfer.length),(0xc1,48,0,0,512))
            info=b'/hw/platformtype=VR4U2P2\n/fw/t2serverversion=3.4.0-ee6bcb43\n/fw/fwversion=2.41.0-942e3e4\n'
            info += self.device_info_suffix
            data=bytes(20)+struct.pack('<I',len(info))+info
            C.memmove(transfer.data,data,len(data));return len(data)
        if request==USBDEVFS_BULK:
            transfer=BulkTransfer.from_buffer_copy(arg)
            self.assertGreater(transfer.timeout,0)
            if self.timeout:raise OSError(errno.ETIMEDOUT,'mock timeout')
            if transfer.ep==0x83:
                C.memmove(transfer.data,b'eye data',8)
                return 8
            self.assertEqual(transfer.ep,0x05)
            self.assertEqual(C.string_at(transfer.data,transfer.length),b'request')
            return transfer.length-1 if self.short else transfer.length
        return 0

    def open(self):return LinuxEyeUsb('/dev/bus/usb/001/002',clock=lambda:self.now)

    def test_identity_claim_bulk_and_release(self):
        with self.open() as device:
            self.assertEqual(device.read(1),b'eye data')
            self.assertEqual(device.write(b'request',1),7)
        self.assertEqual(self.calls,[USBDEVFS_CLAIMINTERFACE,USBDEVFS_BULK,USBDEVFS_BULK,USBDEVFS_RELEASEINTERFACE])
        self.assertEqual(self.closed,[17])
        device.close();self.assertEqual(self.closed,[17])
        with self.assertRaises(RuntimeError):device.read(1)

    def test_bulk_input_size_tracks_service_profile_and_explicit_limit(self):
        lengths = []
        def ioctl(fd, request, arg, *rest):
            if request == USBDEVFS_BULK:
                lengths.append(BulkTransfer.from_buffer_copy(arg).length)
            return self.ioctl(fd, request, arg, *rest)
        with patch('sranipal_linux.usb_transport.fcntl.ioctl', side_effect=ioctl):
            for profile in ('platform-service', 'revision'):
                with LinuxEyeUsb('/dev/bus/usb/001/002', clock=lambda:0, response_profile=profile) as device:
                    device.read(1)
                    device.read(1, max_bytes=512)
        self.assertEqual(lengths, [16384, 512, 65536, 512])

    def test_port_identity_on_open_precedes_interface_claim(self):
        path = '/dev/bus/usb/001/002'
        def ioctl(fd, request, data, *args):
            self.calls.append(request)
            if request == USBDEVFS_CONNINFO_EX:
                data[:] = struct.pack('=IIIIB7s', size, 1, 2, 3, depth, ports)
            return 0
        with patch('sranipal_linux.usb_transport.fcntl.ioctl', side_effect=ioctl):
            for size, depth, ports in ((24, 2, bytes([2, 5])), (18, 2, bytes([2, 4])),
                                       (24, 8, bytes([2, 4])), (24, 2, bytes([2, 0]))):
                self.calls.clear()
                with self.assertRaises(ValueError):
                    LinuxEyeUsb(path, expected_topology='1-2.4')
                self.assertEqual(self.calls, [USBDEVFS_CONNINFO_EX])
            size, depth, ports = 24, 2, bytes([2, 4])
            self.calls.clear()
            with LinuxEyeUsb(path, expected_topology='1-2.4'):
                self.assertEqual(self.calls, [USBDEVFS_CONNINFO_EX, USBDEVFS_CLAIMINTERFACE])

    def test_wrong_identity_closes_without_claim_or_transfer(self):
        self.descriptor=self.descriptor[:8]+bytes(4)+self.descriptor[12:]
        with self.assertRaises(ValueError):self.open()
        self.assertEqual(self.calls,[]);self.assertEqual(self.closed,[17])

    def test_read_device_info_uses_bounded_reference_control_request(self):
        with self.open() as device:
            self.assertEqual(device.read_device_info(1)['/hw/platformtype'],'VR4U2P2')

    def test_platform_info_projection_applies_to_both_transfer_sequences(self):
        self.device_info_suffix = b'annotation\n/fw/upgradeprotocolversion=1\n/vendor/extra=value\n'
        for method in ('read_device_info','query_device_info'):
            with self.subTest(method=method), LinuxEyeUsb('/dev/bus/usb/001/002',clock=lambda:0,
                                                        response_profile='platform-service') as device:
                info = getattr(device,method)(1)
                self.assertEqual(info['/fw/upgradeprotocolversion'],'1')
                self.assertNotIn('/vendor/extra',info)

    def test_explicit_device_info_query_sends_once_and_validates_response(self):
        with self.open() as device:
            self.assertEqual(device.query_device_info(1)['/hw/platformtype'],'VR4U2P2')
            self.assertEqual(self.calls.count(USBDEVFS_CONTROL),2)
            with self.assertRaises(RuntimeError):device.query_device_info(1)
        self.short=True
        with self.open() as device:
            before=self.calls.count(USBDEVFS_CONTROL)
            with self.assertRaises(PartialWriteError):device.query_device_info(1)
            self.assertEqual(self.calls.count(USBDEVFS_CONTROL)-before,1)
            with self.assertRaises(RuntimeError):device.query_device_info(1)

    def test_device_info_query_cannot_run_with_open_channel(self):
        with self.open() as device:
            device.open_channel(0,1);before=self.calls.count(USBDEVFS_CONTROL)
            with self.assertRaises(RuntimeError):device.query_device_info(1)
            self.assertEqual(self.calls.count(USBDEVFS_CONTROL),before)

    def test_cold_device_requires_metadata_request_then_clock_probe_then_channel_open(self):
        prepared = False
        operations = []
        def cold_ioctl(fd, request, arg, *rest):
            nonlocal prepared
            if request == USBDEVFS_CONTROL:
                setup = ControlTransfer.from_buffer_copy(arg)
                operations.append((setup.request_type, setup.request))
                if operations[-1] == (0x41, 0x30):
                    prepared = True
                elif operations[-1] == (0xc1, 0x30) and not prepared:
                    raise OSError(errno.EPIPE, 'no pending metadata')
            return self.ioctl(fd, request, arg, *rest)
        for available, selected in ((True,'ctrl1'), (False,'legacy')):
            with self.subTest(clock=selected), patch('sranipal_linux.usb_transport.fcntl.ioctl', side_effect=cold_ioctl), patch(
                    'sranipal_linux.usbfs_input._urb_ioctl'):
                self.clock_error = None if available else errno.EPIPE
                prepared = False
                operations.clear()
                with LinuxEyeUsb('/dev/bus/usb/001/002', clock=lambda:0, response_profile='platform-service') as device:
                    info = device.query_device_info(1)
                    self.assertEqual(info['/fw/fwversion'], '2.41.0-942e3e4')
                    self.assertEqual(device.probe_clock_method(1), selected)
                    device.open_channel(device.next_unused_channel(), 1)
                    self.assertEqual(operations, [(0x41,48),(0xc1,48),(0xc1,0x46),(0x41,0x41)])

    def test_metadata_disconnect_is_recoverable_only_in_the_reply_phase(self):
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        for fail_direction in (0x41, 0xc1):
            operations = []
            def unplug(fd, request, arg, *rest):
                if request == USBDEVFS_CONTROL:
                    direction = ControlTransfer.from_buffer_copy(arg).request_type
                    operations.append(direction)
                    if direction == fail_direction:
                        raise OSError(errno.ENODEV, 'removed')
                return self.ioctl(fd, request, arg, *rest)
            with self.subTest(fail_direction=fail_direction), patch(
                    'sranipal_linux.usb_transport.fcntl.ioctl', side_effect=unplug), self.open() as device:
                with self.assertRaises(OSError) as caught:
                    device.query_device_info(1)
                self.assertEqual(caught.exception.errno, errno.ENODEV)
                self.assertEqual(isinstance(caught.exception, EyeUsbDisconnected), fail_direction == 0xc1)
                with self.assertRaisesRegex(RuntimeError, 'already attempted'):
                    device.query_device_info(1)
                self.assertEqual(operations, [0x41] if fail_direction == 0x41 else [0x41, 0xc1])

    def test_explicit_tracker_clock_rejects_short_reply(self):
        with self.open() as device:
            self.assertEqual(device.read_tracker_clock_ctrl1(1),0x123456789abcdef0)
            self.short=True
            with self.assertRaises(OSError):device.read_tracker_clock_ctrl1(1)

    def test_clock_probe_selects_ctrl1_or_known_unsupported_without_retry(self):
        with self.open() as device:
            self.assertEqual(device.probe_clock_method(1),'ctrl1')
            with self.assertRaises(RuntimeError):device.probe_clock_method(1)
        self.clock_error=errno.EPIPE
        with self.open() as device:
            self.assertEqual(device.probe_clock_method(1),'legacy')
            with self.assertRaises(RuntimeError):device.probe_clock_method(1)
        self.clock_error=errno.ENODEV
        with self.open() as device:
            with self.assertRaises(OSError):device.probe_clock_method(1)
            with self.assertRaises(RuntimeError):device.probe_clock_method(1)
        self.clock_error=None
        with self.open() as device:
            device.open_channel(0,1)
            with self.assertRaises(RuntimeError):device.probe_clock_method(1)

    def test_legacy_clock_transfers_in_order_and_never_retries_short_writes(self):
        with self.open() as device:
            self.assertEqual(device.read_tracker_clock_legacy(1),123000456)
            before=self.calls.count(USBDEVFS_CONTROL)
            self.legacy_short_at='out'
            with self.assertRaises(PartialWriteError):device.read_tracker_clock_legacy(1)
            self.assertEqual(self.calls.count(USBDEVFS_CONTROL)-before,1)
            self.legacy_short_at='in'
            with self.assertRaises(OSError):device.read_tracker_clock_legacy(1)

    def test_legacy_clock_disconnect_only_recoverable_during_reply(self):
        from sranipal_linux.time_sync import TimeSyncEstimator, sample_legacy_clock
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        for phase, code in (('out', errno.ENODEV), ('in', errno.ENODEV),
                            ('in', errno.ESHUTDOWN), ('in', errno.ETIMEDOUT)):
            with self.subTest(phase=phase, code=code), self.open() as device:
                estimator = TimeSyncEstimator()
                estimator.update(100, 102, 90)
                previous = estimator.last_sample
                failure = OSError(code, 'lost clock transfer')
                transfers = [failure] if phase == 'out' else [22, failure]
                with patch('sranipal_linux.usb_transport.fcntl.ioctl', side_effect=transfers) as ioctl:
                    with self.assertRaises(OSError) as caught:
                        sample_legacy_clock(device, estimator, 1., clock_ns=lambda: 200000)
                self.assertEqual(caught.exception.errno, code)
                self.assertEqual(isinstance(caught.exception, EyeUsbDisconnected),
                                 phase == 'in' and code != errno.ETIMEDOUT)
                directions = [ControlTransfer.from_buffer_copy(call.args[2]).request_type
                              for call in ioctl.call_args_list]
                self.assertEqual(directions, [0x41] if phase == 'out' else [0x41, 0xc1])
                self.assertIs(estimator.last_sample, previous)
                self.assertEqual(estimator.offset, 11)

    def test_legacy_clock_deadline_identifies_whether_request_was_sent(self):
        from sranipal_linux.usb_transport import LegacyClockNotSubmitted, UsbDeadlineExpired
        with self.open() as device:
            device.clock = lambda:1.
            with self.assertRaises(LegacyClockNotSubmitted):device.read_tracker_clock_legacy(1.)
            self.assertEqual(self.calls.count(USBDEVFS_CONTROL),0)
            times = iter((0.,1.))
            device.clock = lambda:next(times)
            with self.assertRaisesRegex(TimeoutError,'request sent') as caught:
                device.read_tracker_clock_legacy(1.)
            self.assertNotIsInstance(caught.exception,UsbDeadlineExpired)
            self.assertEqual(self.calls.count(USBDEVFS_CONTROL),1)

    def test_channel_control_is_explicit_and_uncertain_failure_is_not_retried(self):
        with self.open() as device:
            with self.assertRaises(RuntimeError):device.close_channel(0,1)
            device.open_channel(0,1)
            with self.assertRaises(RuntimeError):device.open_channel(0,1)
            device.close_channel(0,1)
            device.open_channel(1,1);self.control_fail=True
            with self.assertRaises(OSError):device.close_channel(1,1)
            before=len(self.calls)
            with self.assertRaises(RuntimeError):device.close_channel(1,1)
            self.assertEqual(len(self.calls),before)

    def test_local_channel_selection_skips_open_and_uncertain_slots(self):
        with self.open() as device:
            before=len(self.calls);self.assertEqual(device.next_unused_channel(),0)
            self.assertEqual(len(self.calls),before)
            device.open_channel(0,1);self.assertEqual(device.next_unused_channel(),1)
            self.control_fail=True
            with self.assertRaises(OSError):device.open_channel(1,1)
            self.control_fail=False
            self.assertEqual(device.next_unused_channel(),2)
            for index in range(2,12):device.open_channel(index,1)
            with self.assertRaises(RuntimeError):device.next_unused_channel()
            device.close_channel(0,1);self.assertEqual(device.next_unused_channel(),0)
        with self.assertRaises(RuntimeError):device.next_unused_channel()

    def test_timeout_partial_write_and_expired_deadline_do_not_retry(self):
        with self.open() as device:
            self.timeout=True
            self.assertIsNone(device.read(1))
            with self.assertRaises(OSError):device.write(b'request',1)
            self.timeout=False;self.short=True
            with self.assertRaises(PartialWriteError):device.write(b'request',1)
            before=len(self.calls)
            with self.assertRaises(TimeoutError):device.write(b'request',0)
            self.assertEqual(len(self.calls),before)
        self.assertEqual(self.calls.count(USBDEVFS_BULK),3)

    def test_read_deadline_expiring_before_submission_is_a_normal_empty_poll(self):
        from sranipal_linux.tobii_link import ServiceLink
        device=self.open()
        link=ServiceLink(device,incoming_length_mode='total',outgoing_length_mode='total',clock=lambda:self.now)
        try:
            before=len(self.calls)
            self.assertEqual(link.poll(0).events,())
            self.assertFalse(link.closed)
            self.assertEqual(len(self.calls),before)
            with self.assertRaises(TimeoutError):device.write(b'request',0)
            with self.assertRaises(TimeoutError):device.read_tracker_clock_ctrl1(0)
            self.assertEqual(len(self.calls),before)
            self.timeout=True
            self.assertEqual(link.poll(1).events,())
            self.assertFalse(link.closed)
        finally:link.close()

    def test_interrupted_bulk_input_preserves_partial_message_and_original_deadline(self):
        from sranipal_linux.tobii_link import ServiceLink, wrap_service_message
        from test_tobii_link import message
        wire = wrap_service_message(message(0x53, 0, 0x505, body=b'gaze'), length_mode='total')
        pieces = iter((wire[:11], InterruptedError(errno.EINTR, 'signal'), wire[11:]))
        timeouts = []
        def read(fd, command, data, mutate=True):
            if command == USBDEVFS_RELEASEINTERFACE:
                return 0
            transfer = BulkTransfer.from_buffer_copy(data)
            self.assertEqual((command, transfer.ep), (USBDEVFS_BULK, LinuxEyeUsb.READ_ENDPOINT))
            timeouts.append(transfer.timeout)
            chunk = next(pieces)
            if isinstance(chunk, OSError):
                self.now = .75
                raise chunk
            C.memmove(transfer.data, chunk, len(chunk))
            return len(chunk)
        with self.open() as device:
            link = ServiceLink(device,incoming_length_mode='total',outgoing_length_mode='total')
            with patch('sranipal_linux.usb_transport.fcntl.ioctl', side_effect=read):
                self.assertEqual(link.poll(1).events, ())
                self.assertEqual([p.message.payload for p in link.poll(1).events], [b'gaze'])
            self.assertEqual(timeouts, [1000,1000,250])
            self.assertFalse(link.closed)
            link.close()

    def test_input_again_and_signal_at_deadline_leave_interface_claimed(self):
        with self.open() as device:
            for code in (errno.EINTR,errno.EAGAIN):
                self.now = 0
                def interrupted(*args):
                    self.now = 1
                    raise OSError(code,'try again')
                with patch('sranipal_linux.usb_transport.fcntl.ioctl', side_effect=interrupted) as ioctl:
                    self.assertIsNone(device.read(1))
                    self.assertEqual(ioctl.call_count,1)
            self.assertEqual(device.read(2),b'eye data')

    def test_bulk_input_stall_is_terminal_and_never_replays_output(self):
        from sranipal_linux.tobii_link import ServiceLink
        with self.open() as device:
            link = ServiceLink(device,incoming_length_mode='total',outgoing_length_mode='total')
            def stall(fd, command, data, *args):
                if command == USBDEVFS_RELEASEINTERFACE:
                    return 0
                self.assertEqual((command,BulkTransfer.from_buffer_copy(data).ep),
                                 (USBDEVFS_BULK,LinuxEyeUsb.READ_ENDPOINT))
                raise OSError(errno.EPIPE,'endpoint stalled')
            with patch('sranipal_linux.usb_transport.fcntl.ioctl', side_effect=stall) as ioctl:
                with self.assertRaises(OSError) as caught:
                    link.poll(1)
            self.assertEqual(caught.exception.errno,errno.EPIPE)
            self.assertEqual(ioctl.call_count,2)
            self.assertTrue(link.closed)

    def test_interrupted_output_propagates_without_a_second_write(self):
        with self.open() as device:
            with patch('sranipal_linux.usb_transport.fcntl.ioctl', side_effect=OSError(errno.EINTR,'signal')) as ioctl:
                with self.assertRaises(InterruptedError):
                    device.write(b'request',1)
                self.assertEqual(ioctl.call_count,1)

    def test_only_read_disconnect_is_classified_as_recoverable(self):
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        with self.open() as device:
            with patch('sranipal_linux.usb_transport.fcntl.ioctl',side_effect=OSError(errno.ENODEV,'gone')):
                with self.assertRaises(EyeUsbDisconnected):device.read(1)
                with self.assertRaises(OSError) as error:device.write(b'request',1)
                self.assertNotIsInstance(error.exception,EyeUsbDisconnected)

    def test_disappearance_before_first_transfer_closes_only_acquired_fd(self):
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        for method,code in (('os.open',errno.ENOENT),('os.read',errno.ENXIO),('fcntl.ioctl',errno.ENODEV)):
            with self.subTest(method=method),patch('sranipal_linux.usb_transport.'+method,
                                                   side_effect=OSError(code,'device gone')):
                self.closed.clear()
                with self.assertRaises(EyeUsbDisconnected) as caught:self.open()
                self.assertEqual(caught.exception.errno,code)
                self.assertEqual(self.closed,[] if method=='os.open' else [17])

    def test_read_only_controls_report_disconnect_without_clock_fallback(self):
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        with self.open() as device:
            with patch('sranipal_linux.usb_transport.fcntl.ioctl',side_effect=OSError(errno.ESHUTDOWN,'gone')) as ioctl:
                for read in (device.read_device_info,device.probe_clock_method):
                    with self.assertRaises(EyeUsbDisconnected):read(1)
                self.assertEqual(ioctl.call_count,2)
                self.assertEqual([ControlTransfer.from_buffer_copy(args.args[2]).request_type
                                  for args in ioctl.call_args_list],[0xc1,0xc1])

    def test_claim_failure_closes_descriptor(self):
        with patch('sranipal_linux.usb_transport.fcntl.ioctl',side_effect=OSError(errno.EBUSY,'claimed')):
            with self.assertRaises(OSError):self.open()
        self.assertEqual(self.closed,[17])

class UsbHeaderTests(unittest.TestCase):
    def test_control_abi_matches_local_linux_header(self):
        compiler=shutil.which('cc')
        if not compiler:self.skipTest('C compiler unavailable')
        source='#include <stdio.h>\n#include <stddef.h>\n#include <sys/ioctl.h>\n#include <linux/usbdevice_fs.h>\nint main(void){printf("%zu %zu %lu",sizeof(struct usbdevfs_ctrltransfer),offsetof(struct usbdevfs_ctrltransfer,data),(unsigned long)USBDEVFS_CONTROL);}\n'
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'abi.c').write_text(source)
            subprocess.run([compiler,str(root/'abi.c'),'-o',str(root/'abi')],check=True,capture_output=True)
            actual=tuple(map(int,subprocess.check_output([str(root/'abi')]).split()))
        self.assertEqual(actual,(C.sizeof(ControlTransfer),ControlTransfer.data.offset,USBDEVFS_CONTROL))

    def test_abi_matches_local_linux_header(self):
        compiler=shutil.which('cc')
        if not compiler:self.skipTest('C compiler unavailable')
        source='#include <stdio.h>\n#include <stddef.h>\n#include <sys/ioctl.h>\n#include <linux/usbdevice_fs.h>\nint main(void){printf("%zu %zu %lu %lu %lu %lu",sizeof(struct usbdevfs_bulktransfer),offsetof(struct usbdevfs_bulktransfer,data),(unsigned long)USBDEVFS_BULK,(unsigned long)USBDEVFS_CLAIMINTERFACE,(unsigned long)USBDEVFS_RELEASEINTERFACE,(unsigned long)USBDEVFS_CONNINFO_EX(sizeof(struct usbdevfs_conninfo_ex)));}\n'
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'abi.c').write_text(source)
            subprocess.run([compiler,str(root/'abi.c'),'-o',str(root/'abi')],check=True,capture_output=True)
            actual=tuple(map(int,subprocess.check_output([str(root/'abi')]).split()))
        self.assertEqual(actual,(C.sizeof(BulkTransfer),BulkTransfer.data.offset,USBDEVFS_BULK,USBDEVFS_CLAIMINTERFACE,USBDEVFS_RELEASEINTERFACE,USBDEVFS_CONNINFO_EX))
