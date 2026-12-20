"""Native wire ownership, unsafe boundary guards and host-session behavior."""
import ctypes as C
import gc
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import Mock,patch
import weakref
from sranipal_linux.rust_library import default_library
from sranipal_linux.rust_wire import RustFramer,RustBrokerState,FRAME_OUTPUT,BROKER_OUTPUT,library
from sranipal_linux.tobii_protocol import ServiceMessage,ServiceFramer,ServiceProtocolError,RequestBroker,RequestDeadlineExpired
from sranipal_linux.tobii_link import PlatformUsbFramer,UsbServiceFramer,ServiceLink,wrap_service_message,platform_usb_writes
from sranipal_linux.tobii_commands import calibration_start,TobiiCommand

def message(data=b''):
    return ServiceMessage(0x53,0,0,0x505,7,data).encode(backend='python')
def envelope(mask,data):return struct.pack('<II',mask,len(data)+8)+data

@unittest.skipUnless(default_library().is_file(),'Build the Rust library first')
class RustWireTests(unittest.TestCase):
    def test_encoding_wrapping_and_fragmentation_equal_python_at_boundaries(self):
        for length in [0,1,486,487,488,1000,4061,4062,4063,10000,1048550]:
            command=TobiiCommand(1110,0xffffffff,bytes(length))
            a=command.encode(backend='python');b=command.encode(backend='rust');self.assertEqual(a,b)
            for channel in [0,11]:
                self.assertEqual(platform_usb_writes(a,channel=channel,backend='rust'),
                                 platform_usb_writes(a,channel=channel,backend='python'))
            for mode in ['total','excludes-prefix']:
                self.assertEqual(wrap_service_message(a,length_mode=mode,direction=0xffffffff,backend='rust'),
                                 wrap_service_message(a,length_mode=mode,direction=0xffffffff,backend='python'))

    def test_fragmentation_coalescing_and_mutable_caller_buffer_ownership(self):
        raw=message(b'first')+message(b'last')
        for factory,wire in [
            (lambda backend:ServiceFramer(backend=backend),raw),
            (lambda backend:UsbServiceFramer(length_mode='total',backend=backend),
             wrap_service_message(message(b'first'),length_mode='total',backend='python')+
             wrap_service_message(message(b'last'),length_mode='total',backend='python')),
            (lambda backend:PlatformUsbFramer(channel=0,backend=backend),
             envelope(1,raw[:5])+envelope(2,b'ignored')+envelope(3,raw[5:]))]:
            for split in range(1,len(wire)):
                python=factory('python');rust=factory('rust')
                try:
                    left=bytearray(wire[:split]);a=python.feed(left);b=rust.feed(left);left[:]=bytes(len(left))
                    a+=python.feed(wire[split:]);b+=rust.feed(wire[split:]);self.assertEqual(a,b)
                    python.finish();rust.finish()
                finally:python.close();rust.close()

    def test_large_public_feed_splits_native_calls_without_losing_order(self):
        # Two near-limit messages exceed the bounded single C-call input size.
        raw=message(b'x'*1048550)+message(b'y'*100)
        for backend in ['python','rust']:
            f=ServiceFramer(backend=backend)
            try:
                actual=f.feed(raw);self.assertEqual([m.payload[0] for m in actual],[120,121]);f.finish()
                bad=raw+struct.pack('>6I',0x53,0,0,0x505,0,0xffffffff)
                with self.assertRaises(ServiceProtocolError):f.feed(bad)
                self.assertEqual(f.feed(message(b'after'))[0].payload,b'after');f.finish()
            finally:f.close()

    def test_native_framer_output_bounds_fail_without_consuming_input(self):
        lib=library();f=RustFramer(1);self.addCleanup(f.close)
        raw=message(b'payload');self.assertEqual(f.feed(raw[:10]),[])
        output=C.create_string_buffer(FRAME_OUTPUT+2);output[0]=b'A';output[-1]=b'Z'
        at=C.byref(output,1);written=C.c_size_t(991);tail=raw[10:]
        args=[f._handle,1,C.c_char_p(tail),len(tail),at,FRAME_OUTPUT,C.byref(written)]
        for index,value,status in [(0,0,5),(1,99,1),(2,None,1),(3,1048577,1),(4,None,1),(5,FRAME_OUTPUT-1,1),(6,None,1)]:
            bad=args.copy();bad[index]=value;self.assertEqual(lib.srl_wire_framer(*bad),status)
            self.assertEqual(written.value,991);self.assertEqual((output[0],output[-1]),(b'A',b'Z'))
            self.assertEqual(output[1:50],bytes(49))
        self.assertEqual(f.buffered_bytes,10)
        self.assertEqual(lib.srl_wire_framer(*args),0);self.assertEqual(written.value,4+28+7)
        self.assertEqual((output[0],output[-1]),(b'A',b'Z'));f.finish()
        # Caller input/output overlap is explicitly supported.
        C.memmove(output,raw,len(raw));written.value=991
        self.assertEqual(lib.srl_wire_framer(f._handle,1,output,len(raw),output,FRAME_OUTPUT,C.byref(written)),0)
        self.assertEqual(bytes(output[32:39]),b'payload')

    def test_malformed_native_feed_resets_but_finish_preserves_partial_input(self):
        f=RustFramer(4,0);self.addCleanup(f.close);raw=message(b'gaze')
        wire=envelope(1,raw+raw)
        self.assertEqual(len(f.feed(wire[:8+len(raw)+7])),1)
        with self.assertRaisesRegex(ServiceProtocolError,'Truncated USB envelope'):f.finish()
        self.assertEqual(len(f.feed(wire[8+len(raw)+7:])),1);f.finish()
        with self.assertRaises(ServiceProtocolError):f.feed(struct.pack('<II',1,0xffffffff))
        self.assertEqual(len(f.feed(envelope(1,raw))),1);f.finish()

    def test_native_handle_finalization_and_wrong_resource_kind(self):
        lib=library();f=RustFramer(1);handle=f._handle;ref=weakref.ref(f)
        del f;gc.collect();self.assertIsNone(ref());self.assertEqual(lib.srl_wire_close(handle),5)
        f=RustFramer(1);self.assertNotEqual(f._handle,handle);self.addCleanup(f.close)
        b=RustBrokerState(4);self.addCleanup(b.close)
        out=C.create_string_buffer(FRAME_OUTPUT);length=C.c_size_t(7)
        self.assertEqual(lib.srl_wire_framer(b._handle,2,None,0,out,len(out),C.byref(length)),5)
        self.assertEqual(length.value,7)
        f.close();f.close()
        with self.assertRaisesRegex(RuntimeError,'closed'):f.feed(b'')

    def test_broker_failure_is_transactional_and_invalid_ids_cannot_wrap(self):
        for backend in ['python','rust']:
            now=[0.];b=RequestBroker(clock=lambda:now[0],timeout=1,backend=backend);self.addCleanup(b.close)
            with self.assertRaises(ValueError):b.request(lambda identity:calibration_start(identity+1))
            now[0]=float('nan')
            with self.assertRaises(ValueError):b.request(calibration_start)
            now[0]=0.;command=b.request(calibration_start);self.assertEqual(command.message_id,1)
            for bad in [2**32+1,-1,True]:
                with self.assertRaises(ServiceProtocolError):b.accept(ServiceMessage(0x52,bad,0,1010,0,b''))
                self.assertEqual(b.pending_count,1)
            # Unrelated response must not consult (or fail on) the clock.
            with patch.object(b,'clock',side_effect=AssertionError('unexpected clock access')):
                with self.assertRaises(ServiceProtocolError):b.accept(ServiceMessage(0x52,2,0,1010,0,b''))
            now[0]=1.
            with self.assertRaises(RequestDeadlineExpired) as exc:b.accept(ServiceMessage(0x52,1,0,1010,0,b''))
            self.assertEqual(exc.exception.pending.deadline,1.);self.assertEqual(b.pending_count,0)
            now[0]=2.;b.request(calibration_start);self.assertEqual(len(b.disconnect()),1)
            self.assertEqual(b.request(calibration_start).message_id,3)

    def test_broker_ffi_capacity_does_not_commit_and_all_pending_records_fit(self):
        b=RustBrokerState(4096);self.addCleanup(b.close);lib=library()
        out=C.create_string_buffer(BROKER_OUTPUT);length=C.c_size_t(77)
        self.assertEqual(lib.srl_wire_broker(b._handle,2,1,1010,0.,1.,out,BROKER_OUTPUT-1,C.byref(length)),1)
        self.assertEqual(length.value,77);self.assertEqual(b.action(1)[0][1],1)
        for identity in range(1,4097):b.action(2,identity,1010,0.,1.)
        with self.assertRaisesRegex(RuntimeError,'Too many'):b.action(1)
        metadata,items=b.action(4,now=1.);self.assertEqual(metadata[2],0)
        self.assertEqual([x.message_id for x in items],list(range(1,4097)))

    def test_selection_is_frozen_and_link_close_releases_native_resources(self):
        from test_tobii_link import FakeUsb
        usb=FakeUsb();link=ServiceLink(usb,platform_channel=0,backend='rust');link.open_platform_channel(1.)
        with patch.dict(os.environ,SRANIPAL_LINUX_WIRE='invalid'):
            command=link.request(calibration_start)
            reply=ServiceMessage(0x52,command.message_id,0,1010,0,b'').encode(backend='python')
            usb.reads=[envelope(1,reply)];self.assertEqual(len(link.poll(1.).responses),1)
            link.close()
        self.assertTrue(usb.closed);self.assertTrue(link.framer._native.closed);self.assertTrue(link.broker._native.closed)
        self.assertEqual(link.broker.pending_count,0)

    def test_transport_is_closed_even_when_native_state_cleanup_fails(self):
        from test_tobii_link import FakeUsb
        usb=FakeUsb();link=ServiceLink(usb,platform_channel=0,backend='rust')
        with patch.object(link.broker,'disconnect',side_effect=RuntimeError('poisoned state')):
            with self.assertRaisesRegex(RuntimeError,'poisoned'):link.close()
        self.assertTrue(usb.closed);self.assertTrue(link.framer._native.closed);self.assertTrue(link.broker._native.closed)

    def test_missing_library_fails_before_transport_open_even_in_wearable_mode(self):
        from test_eye_service_cli import CliTests
        from sranipal_linux.eye_service_cli import _run_once
        for settings,error in [({'SRANIPAL_LINUX_WIRE':'bad'},ValueError),
                ({'SRANIPAL_LINUX_WIRE':'rust','SRANIPAL_LINUX_RUST_LIBRARY':'/missing-wire.so'},OSError)]:
            with patch.dict(os.environ,settings):
                transport=Mock(side_effect=AssertionError('device opened'))
                with self.assertRaises(error):_run_once(CliTests().args(),transport_factory=transport)
                transport.assert_not_called()

    def test_standalone_replay_matches_metadata_hash_and_rejects_truncation(self):
        cli=Path(__file__).resolve().parents[1]/'rust/target/release/sranipal-wire'
        if not cli.exists():self.skipTest('Build the standalone wire replay command')
        raw=message(b'first')+message(b'second');wire=envelope(3,raw)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'capture.bin';path.write_bytes(wire)
            command=[str(cli),'--profile','platform','--channel','0','--input',str(path),'--chunk-size','7','--details','on']
            result=subprocess.run(command,check=True,capture_output=True,text=True)
            records=[json.loads(line) for line in result.stdout.splitlines()];summary=records[-1]
            self.assertEqual(summary['messages'],2);self.assertEqual(summary['input_sha256'],hashlib.sha256(wire).hexdigest())
            digest=hashlib.sha256()
            for data in [b'first',b'second']:digest.update(struct.pack('<7I',3,0x53,0,0,0x505,7,len(data))+data)
            self.assertEqual(summary['messages_sha256'],digest.hexdigest());self.assertEqual(summary['device_operations'],0)
            path.write_bytes(wire[:-1]);result=subprocess.run(command,capture_output=True,text=True)
            self.assertNotEqual(result.returncode,0);self.assertIn('incomplete stream',result.stderr)
            fifo=Path(tmp)/'fifo';os.mkfifo(fifo)
            blocked=command.copy();blocked[blocked.index('--input')+1]=str(fifo)
            result=subprocess.run(blocked,capture_output=True,text=True,timeout=2)
            self.assertNotEqual(result.returncode,0);self.assertIn('regular file',result.stderr)
