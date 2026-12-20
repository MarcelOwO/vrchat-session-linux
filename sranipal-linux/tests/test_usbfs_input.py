"""Exercise asynchronous usbfs ownership, ordering and shutdown without a device."""
import ctypes as C
import errno
import os
from pathlib import Path
import select
import shutil
import stat
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.tobii_link import ServiceLink
from sranipal_linux.usb_transport import ControlTransfer, EyeUsbDisconnected, LinuxEyeUsb, USBDEVFS_CONTROL
from sranipal_linux.usbfs_input import BulkUrb, DISCARDURB, READ_BYTES, READ_DEPTH, REAPURBNDELAY, SUBMITURB


class UsbfsFixture:
    def __init__(self):
        self.pending = []
        self.completions = []
        self.submissions = []
        self.discards = []
        self.controls = []
        self.polls = []
        self.closed = False
        self.fail_submit = None
        self.flags = None
        self.clock = 0.

    def async_ioctl(self, fd, command, pointer):
        if command == SUBMITURB:
            if len(self.submissions) == self.fail_submit:
                raise OSError(errno.ENOMEM, 'submit')
            if pointer in self.pending or pointer in self.completions:
                raise AssertionError('slot submitted while owned by the kernel')
            urb = BulkUrb.from_address(pointer)
            if (urb.type, urb.endpoint, urb.buffer_length) != (3, 0x83, READ_BYTES):
                raise AssertionError('unexpected USB request')
            self.pending.append(pointer)
            self.submissions.append(pointer)
        elif command == REAPURBNDELAY:
            if not self.completions:
                raise BlockingIOError(errno.EAGAIN, 'completion queue empty')
            C.c_void_p.from_address(pointer).value = self.completions.pop(0)
        elif command == DISCARDURB:
            if pointer not in self.pending:
                raise OSError(errno.EINVAL, 'already completed')
            self.discards.append(pointer)
            self.complete(pointer, b'', status=-errno.ENOENT)
        else:
            raise AssertionError('unexpected ioctl')

    def complete(self, pointer, data, status=0):
        self.pending.remove(pointer)
        urb = BulkUrb.from_address(pointer)
        C.memmove(urb.buffer, data, len(data))
        urb.status, urb.actual_length = status, len(data)
        self.completions.append(pointer)

    def ioctl(self, fd, command, data, *unused):
        if command == USBDEVFS_CONTROL:
            setup = ControlTransfer.from_buffer_copy(data)
            self.controls.append((setup.request, setup.value, len(self.submissions)))
        return 0

    def register(self, fd, flags):
        if flags != select.POLLOUT:
            raise AssertionError('usbfs completion needs POLLOUT')

    def poll(self, timeout):
        self.polls.append(timeout)
        if self.flags is not None:
            return [(17,self.flags)]
        return [(17,select.POLLOUT)] if self.completions else []

    def close(self, fd):
        self.pending.clear()
        self.completions.clear()
        self.closed = True


class InputQueueTests(unittest.TestCase):
    def setUp(self):
        self.usb = UsbfsFixture()
        descriptor = struct.pack('<BB6xHH6x',18,1,0x2104,0x020f)
        for item in (patch('sranipal_linux.usb_transport.fcntl.ioctl', side_effect=self.usb.ioctl),
                     patch('sranipal_linux.usbfs_input.select.poll', return_value=self.usb),
                     patch('sranipal_linux.usbfs_input._urb_ioctl', side_effect=self.usb.async_ioctl)):
            item.start()
            self.addCleanup(item.stop)
        fd = os.open(os.devnull, os.O_RDWR)
        real_close = os.close
        def close(descriptor):
            if descriptor == fd and not self.usb.closed:
                self.usb.close(fd)
            real_close(descriptor)
        hook = patch('sranipal_linux.usb_transport.os.close', side_effect=close)
        hook.start()
        self.addCleanup(hook.stop)
        with patch('sranipal_linux.usb_transport.os.open', return_value=fd), patch(
                'sranipal_linux.usb_transport.os.fstat', return_value=SimpleNamespace(
                    st_mode=stat.S_IFCHR, st_rdev=189<<8)), patch('sranipal_linux.usb_transport.os.read', return_value=descriptor):
            self.device = LinuxEyeUsb('/dev/bus/usb/001/002', response_profile='platform-service',
                                      clock=lambda:self.usb.clock)
        self.addCleanup(self.device.close)

    def test_priming_reap_replenishment_and_order_across_read_bounds(self):
        d, usb = self.device, self.usb
        d.open_channel(0, 1)
        first, second, third, fourth = usb.pending
        self.assertEqual(usb.controls, [(0x41, 0, 4)])
        usb.complete(second, b'second')
        self.assertIsNone(d.read(1))
        usb.complete(first, b'first')
        self.assertEqual(d.read(1, max_bytes=2), b'fi')
        self.assertEqual(usb.submissions, [first,second,third,fourth,first])
        self.assertIsNone(d.read(0))
        self.assertEqual(d.read(1), b'rst')
        self.assertEqual(d.read(1), b'second')
        self.assertEqual(usb.pending, [third,fourth,first,second])
        usb.complete(third, b'')
        self.assertEqual(d.read(1), b'')
        self.assertEqual(len(usb.pending), READ_DEPTH)
        self.assertEqual(d.input_queue_status, {'depth':4, 'transfer_bytes':16384, 'transfers_received':3,
                                               'bytes_received':11, 'poll_timeouts':1})

    def test_last_channel_cancels_and_reaps_while_other_channel_keeps_queue(self):
        d, usb = self.device, self.usb
        d.open_channel(1, 1)
        first, second, third, fourth = usb.pending
        d.open_channel(2,1)
        d.close_channel(1,1)
        self.assertEqual(usb.pending, [first,second,third,fourth])
        usb.complete(fourth,b'previous session')
        d.close_channel(2,1)
        self.assertEqual(usb.discards, [first,second,third])
        self.assertFalse(usb.pending or usb.completions or usb.closed)
        d.open_channel(0,1)
        self.assertIsNone(d.read(1))
        self.assertEqual(len(usb.submissions), 8)
        self.assertEqual([item[:2] for item in usb.controls], [(65,1),(65,2),(66,1),(66,2),(65,0)])

    def test_partial_priming_failure_closes_before_channel_command(self):
        self.usb.fail_submit = 2
        with self.assertRaisesRegex(OSError, 'submit'):
            self.device.open_channel(0, 1)
        self.assertTrue(self.usb.closed)
        self.assertEqual(len(self.usb.submissions), 2)
        self.assertFalse(self.usb.controls or self.usb.pending)

    def test_completion_error_does_not_submit_replacement(self):
        self.device.open_channel(0, 1)
        self.usb.complete(self.usb.pending[0], b'', -errno.ESHUTDOWN)
        with self.assertRaises(EyeUsbDisconnected):
            self.device.read(1)
        self.assertTrue(self.usb.closed)
        self.assertEqual(len(self.usb.submissions), 4)

    def test_completed_slot_with_invalid_length_ends_capture(self):
        self.device.open_channel(0, 1)
        address = self.usb.pending[0]
        self.usb.complete(address,b'')
        BulkUrb.from_address(address).actual_length = READ_BYTES+1
        with self.assertRaisesRegex(OSError, 'length'):
            self.device.read(1)
        self.assertTrue(self.usb.closed)
        self.assertEqual(len(self.usb.submissions), 4)

    def test_resubmit_failure_closes_remaining_slots(self):
        self.device.open_channel(0, 1)
        self.usb.complete(self.usb.pending[0], b'data')
        self.usb.fail_submit = 4
        with self.assertRaises(OSError):
            self.device.read(1)
        self.assertTrue(self.usb.closed)
        self.assertFalse(self.usb.pending or self.usb.completions)

    def test_signal_keeps_original_deadline_and_poll_hangup_disconnects(self):
        self.device.open_channel(0, 1)
        def interrupt(timeout):
            self.usb.clock = 1.
            raise InterruptedError()
        with patch.object(self.usb, 'poll', side_effect=interrupt) as wait:
            self.assertIsNone(self.device.read(1))
        self.assertEqual(wait.call_count, 1)
        self.assertEqual(len(self.usb.pending), READ_DEPTH)
        self.usb.flags = select.POLLHUP
        with self.assertRaises(EyeUsbDisconnected):
            self.device.read(2)
        self.assertTrue(self.usb.closed)

    def test_service_link_reads_fragmented_messages_during_consumer_delay(self):
        link = ServiceLink(self.device, platform_channel=0)
        link.open_platform_channel(1)
        def event(opcode, payload):
            return struct.pack('>6I', 0x53,0,0,opcode,0,len(payload)+2) + b'\0\0' + payload
        gaze = event(0x505, b'gaze')
        image = event(0x508, bytes(range(251))*190)
        wire = struct.pack('<II', 1, 8+len(gaze)+len(image)) + gaze + image
        inputs = self.usb.pending.copy()
        for i in range(0,len(wire),READ_BYTES):
            self.usb.complete(inputs[i//READ_BYTES], wire[i:i+READ_BYTES])
        self.assertEqual([p.message.payload for p in link.poll(1).events], [b'gaze'])
        self.assertFalse(link.poll(1).events)
        self.assertEqual([p.message.payload for p in link.poll(1).events], [bytes(range(251))*190])
        link.close_platform_channel(1)
        link.close()
        self.assertTrue(self.usb.closed)

    def test_queued_stereo_and_gaze_reach_native_sdk_and_queue_diagnostics(self):
        from contextlib import ExitStack
        from sranipal_linux.eye_diagnostics import EyeDiagnosticsServer
        from sranipal_linux.eye_service import EyeService, EyeServiceState
        from sranipal_linux.eye_session import EyeSession, HTC_EYE_STREAMS, SessionState
        from sranipal_linux.frames import EyeDataV2
        from test_eye_service_integration import envelope, event_image, event_wearable, inner
        import json
        library = os.getenv('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        native = C.CDLL(library)
        native.Initial.argtypes = [C.c_int32, C.c_void_p]
        native.GetEyeData_v2.argtypes = [C.POINTER(EyeDataV2)]
        link = ServiceLink(self.device, platform_channel=0, clock=lambda:10.)
        link.open_platform_channel(20.)
        session = EyeSession(link, response_profile='platform-service', streams=HTC_EYE_STREAMS)
        session.state = SessionState.STREAMING
        session.subscribed = list(HTC_EYE_STREAMS)
        wire = envelope(inner(0x53,0,0x505,event_wearable(100)) +
                        inner(0x53,0,0x508,event_image(0)) + inner(0x53,0,0x508,event_image(1)) +
                        inner(0x53,0,0x505,event_wearable(101)))
        parts = [wire[i:i+READ_BYTES] for i in range(0,len(wire),READ_BYTES)]
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_HID_NODE='frame',
                SRANIPAL_LINUX_FRAME_DIR=directory), patch.object(self.device, 'read_tracker_clock_ctrl1', return_value=9000000):
            with EyeService(session, clock_method='ctrl1', sync_interval=2,
                            clock=lambda:10., clock_ns=lambda:10_000_000_000) as service, ExitStack() as cleanup:
                service.state = EyeServiceState.STREAMING
                service.runtime.activate_output()
                for pointer, part in zip(self.usb.pending.copy(), parts):
                    self.usb.complete(pointer, part)
                sequences = []
                for i in range(len(parts)):
                    for frame in service.step(20.):
                        if not sequences:
                            self.assertEqual(native.Initial(2,None), 0)
                            cleanup.callback(native.Release, 2)
                        received = EyeDataV2()
                        self.assertEqual(native.GetEyeData_v2(C.byref(received)), 0)
                        self.assertEqual(bytes(received), bytes(frame))
                        sequences.append(received.frame_sequence)
                    if i+READ_DEPTH < len(parts):
                        self.usb.complete(self.usb.pending[0], parts[i+READ_DEPTH])
                self.assertEqual(sequences, [100,101])
                self.assertEqual(service.runtime.image_updates_by_eye, [1,1])
                diagnostics = EyeDiagnosticsServer(directory=directory)
                diagnostics.update(service)
                counters = json.loads(diagnostics._snapshot)['usb_input_queue']
                self.assertEqual((counters['transfers_received'],counters['bytes_received']), (len(parts),len(wire)))

class AbiTests(unittest.TestCase):
    def test_urb_abi_matches_kernel_header(self):
        compiler = shutil.which('cc')
        if not compiler:
            self.skipTest('C compiler unavailable')
        source = """
#include <linux/usbdevice_fs.h>
#include <sys/ioctl.h>
#include <stddef.h>
#include <stdio.h>
int main(void) {
    printf("%zu %zu %zu %zu %zu %lu %lu %lu", sizeof(struct usbdevfs_urb),
           offsetof(struct usbdevfs_urb, status), offsetof(struct usbdevfs_urb, buffer),
           offsetof(struct usbdevfs_urb, actual_length), offsetof(struct usbdevfs_urb, usercontext),
           (unsigned long)USBDEVFS_SUBMITURB, (unsigned long)USBDEVFS_DISCARDURB,
           (unsigned long)USBDEVFS_REAPURBNDELAY);
}
"""
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory)/'abi'
            subprocess.run([compiler,'-x','c','-','-o',str(executable)],input=source.encode(),check=True)
            observed = tuple(map(int,subprocess.check_output([executable]).split()))
        self.assertEqual(observed, (C.sizeof(BulkUrb), BulkUrb.status.offset, BulkUrb.buffer.offset,
                                   BulkUrb.actual_length.offset, BulkUrb.usercontext.offset,
                                   SUBMITURB, DISCARDURB, REAPURBNDELAY))
