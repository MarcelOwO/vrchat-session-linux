import ctypes as C
import errno
import gc
import os
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import weakref
from sranipal_linux.time_sync import TimeSyncEstimator,sample_ctrl1_clock,sample_legacy_clock
from sranipal_linux.rust_time_sync import library,OUTPUT

class RustTimeSyncTests(unittest.TestCase):
    def estimator(self):
        e=TimeSyncEstimator(backend='rust');self.addCleanup(e.close);return e

    def test_atomic_gate_uses_selected_sample_and_skips_snapshot(self):
        e = self.estimator()
        before = e._cache.copy()
        with patch.object(e, '_action', side_effect=AssertionError('unexpected history snapshot')):
            self.assertEqual(e.wearable_clock_gate(50, .01), 'unsynchronized')
        self.assertEqual(e._cache, before)
        e.offset = -25
        self.assertEqual(e.wearable_clock_gate(50, None), 'allow')
        self.assertEqual(e.wearable_clock_gate(50, .01), 'stale')
        self.assertTrue(e.update(100, 100, 80))
        self.assertTrue(e.update(200, 900, 444))
        self.assertFalse(e.update(901, 10000, 888))
        self.assertEqual(e.selected_sample.host_after, 100)
        before = e._cache.copy()
        with patch.object(e, '_action', side_effect=AssertionError('unexpected history snapshot')):
            self.assertEqual(e.wearable_clock_gate(99, .001), 'stale')
            self.assertEqual(e.wearable_clock_gate(1100, .001), 'allow')
            self.assertEqual(e.wearable_clock_gate(1101, .001), 'stale')
        self.assertEqual(e._cache, before)
        e.reset()
        self.assertEqual(e.wearable_clock_gate(1101, None), 'unsynchronized')

    def test_earlier_wire_library_binds_until_explicit_gate_preflight(self):
        from unittest.mock import Mock
        from sranipal_linux import rust_time_sync
        # CDLL fails attribute lookup when an older binary lacks a new symbol.
        class EarlierLibrary:
            srl_timesync_create = Mock()
            srl_timesync_close = Mock()
            srl_timesync_step = Mock()
            srl_tracker_clock_codec = Mock()
        old = EarlierLibrary()
        with patch.object(rust_time_sync, 'default_library', return_value='older-estimator.so'), patch.object(
                rust_time_sync, 'load_library', return_value=old):
            self.assertIs(rust_time_sync.library(), old)
            with self.assertRaisesRegex(AttributeError, 'srl_timesync_wearable_gate'):
                rust_time_sync.prepare_wearable_clock_gate()

    def test_gate_raw_flags_limits_and_closed_handle(self):
        from sranipal_linux.rust_time_sync import prepare_wearable_clock_gate
        gate = prepare_wearable_clock_gate()
        e = self.estimator()
        e.update(10, 10, 10)
        for flag, age in ((2, 1.), (1, float('inf')), (1, float('nan')), (1, 0.), (1, -.1)):
            self.assertEqual(gate(e._handle, 10, flag, age), -1)
        self.assertEqual(e.wearable_clock_gate(10, .1), 'allow')
        for stamp in (-1, 1 << 64, True):
            with self.assertRaises(ValueError):
                e.wearable_clock_gate(stamp, None)
        e.close()
        self.assertEqual(gate(e._handle, 10, 1, .1), -5)
        with self.assertRaisesRegex(RuntimeError, 'closed'):
            e.wearable_clock_gate(10, None)

    def test_stable_identity_distinguishes_timeout_slow_and_duplicate_completion(self):
        e=self.estimator();e.update(1000,1100,500);first=e.last_sample
        self.assertIs(e.last_sample,first);self.assertIs(e.samples[0],first);self.assertIs(e.selected_sample,first)
        transport=SimpleNamespace(read_tracker_clock_ctrl1=lambda _:(_ for _ in ()).throw(OSError(errno.ETIMEDOUT,'timeout')))
        self.assertFalse(sample_ctrl1_clock(transport,e,1.,clock_ns=lambda:2000000));self.assertIs(e.last_sample,first)
        self.assertFalse(e.update(2000,8001,1000));slow=e.last_sample
        self.assertIsNot(slow,first);self.assertIs(e.last_sample,slow)
        self.assertIs(e.selected_sample,first);self.assertEqual(e.offset,550)
        self.assertFalse(e.update(2000,8001,1000));self.assertEqual(e.last_sample,slow);self.assertIsNot(e.last_sample,slow)
        # A slow sample is not in accepted history, so it does not impose a later monotonic bound.
        self.assertTrue(e.update(3000,3100,2500));self.assertEqual(e.selected_sample,e.last_sample)

    def test_window_and_tie_boundaries(self):
        e=self.estimator();e.update(0,0,0);first=e.last_sample
        e.update(29999999,30000000,0);self.assertIs(e.selected_sample,first)
        e.update(30000000,30000001,0);self.assertIsNot(e.selected_sample,first)
        e.reset();e.update(0,1,0);e.update(29999,30001,20000)
        self.assertIs(e.selected_sample,e.last_sample)
        self.assertEqual(e.offset,10000)

    def test_bad_samples_keep_all_views_and_identity(self):
        e=self.estimator();e.update(1000,1100,500);sample=e.last_sample
        before=(e.samples,e.selected_sample,e.last_sample,e.offset)
        for values in ((-1,100,0),(0,1,True),(0,1,1<<62),(0,1,0),(3000,2999,2000),(1.,2,0)):
            with self.assertRaises(ValueError):e.update(*values)
            self.assertEqual((e.samples,e.selected_sample,e.last_sample,e.offset),before)
            self.assertIs(e.last_sample,sample)

    def test_ring_reset_and_explicit_replay_offset(self):
        e=self.estimator()
        for i in range(12):e.update(i*100,i*100+10,i*100)
        self.assertEqual(len(e.samples),10);self.assertEqual(e.samples[0].host_before,200)
        retained=e.last_sample;e.offset=-1001
        self.assertEqual(e.offset,-1001);self.assertIs(e.last_sample,retained)
        e.offset=None;self.assertIsNone(e.offset);e.update(1200,1210,1200);self.assertEqual(e.offset,5)
        e.reset();self.assertEqual(e.samples,[]);self.assertIsNone(e.last_sample);self.assertIsNone(e.selected_sample)
        self.assertIsNone(e.offset);e.update(0,0,0);self.assertIsNot(e.last_sample,retained)

    def test_codec_and_sample_transport_failures_do_not_invent_samples(self):
        e=self.estimator();e.update(1000,1100,500);sample=e.last_sample
        for method,name in ((sample_ctrl1_clock,'read_tracker_clock_ctrl1'),(sample_legacy_clock,'read_tracker_clock_legacy')):
            for code in (errno.ENODEV,errno.EIO):
                def fail(_):raise OSError(code,'transport failure')
                with self.assertRaises(OSError):method(SimpleNamespace(**{name:fail}),e,1.,clock_ns=lambda:2000000)
                self.assertIs(e.last_sample,sample)
        def legacy_timeout(_):raise TimeoutError(errno.ETIMEDOUT,'OUT sent, reply missing')
        with self.assertRaises(TimeoutError):sample_legacy_clock(SimpleNamespace(read_tracker_clock_legacy=legacy_timeout),e,1.,clock_ns=lambda:2000000)
        self.assertIs(e.last_sample,sample)

    def test_c_capacity_and_bounds_fail_before_mutation(self):
        e=self.estimator();e.update(1000,1100,500)
        output=C.create_string_buffer(b'x'*OUTPUT);written=C.c_size_t(999)
        for data,capacity,status in ((struct.pack('<3Q',2000,2100,1500),OUTPUT-1,1),
                                     (struct.pack('<3Q',1<<62,1<<62,0),OUTPUT,10),
                                     (struct.pack('<3Q',0,1,0),OUTPUT,11)):
            self.assertEqual(library().srl_timesync_step(e._handle,1,C.c_char_p(data),len(data),output,capacity,C.byref(written)),status)
            self.assertEqual(output.raw,b'x'*OUTPUT+b'\0');self.assertEqual(written.value,999)
        self.assertEqual(e.offset,550);self.assertEqual(len(e.samples),1)

    def test_c_aliasing_overlap_and_null_empty_input(self):
        e=self.estimator();output=C.create_string_buffer(OUTPUT);written=C.c_size_t()
        data=struct.pack('<3Q',1000,1100,500);C.memmove(output,data,len(data))
        self.assertEqual(library().srl_timesync_step(e._handle,1,output,len(data),output,OUTPUT,C.byref(written)),0)
        self.assertEqual(struct.unpack_from('<q',output.raw,8)[0],550);self.assertEqual(written.value,128)
        before=output.raw
        self.assertEqual(library().srl_timesync_step(e._handle,2,None,0,output,OUTPUT,C.cast(output,C.POINTER(C.c_size_t))),1)
        self.assertEqual(output.raw,before);self.assertEqual(e.offset,550)
        self.assertEqual(library().srl_timesync_step(e._handle,2,None,0,output,OUTPUT,C.byref(written)),0)
        self.assertIsNone(e.offset)

    def test_closed_handles_and_finalizer(self):
        e=self.estimator();handle=e._handle;e.close();e.close()
        with self.assertRaises(RuntimeError):e.update(0,0,0)
        self.assertEqual(library().srl_timesync_close(handle),5)
        next=TimeSyncEstimator(backend='rust');self.assertNotEqual(next._handle,handle)
        handle=next._handle;ref=weakref.ref(next);del next;gc.collect();self.assertIsNone(ref())
        self.assertEqual(library().srl_timesync_close(handle),5)

    def test_eye_session_pins_backend_and_preflight_precedes_usb_open(self):
        from sranipal_linux.eye_session import EyeSession
        from sranipal_linux.usb_transport import LinuxEyeUsb
        with patch.dict(os.environ,{'SRANIPAL_LINUX_WIRE':'python'}):
            session=EyeSession(SimpleNamespace(wire_backend='rust'),response_profile='platform-service')
        self.addCleanup(session.time_sync.close);self.addCleanup(session.limited_images.close)
        self.assertEqual(session.time_sync.backend,'rust')
        with patch('sranipal_linux.rust_time_sync.library',side_effect=RuntimeError('missing symbols')),patch(
                'sranipal_linux.usb_transport.os.open') as opened:
            with self.assertRaisesRegex(RuntimeError,'missing symbols'):
                LinuxEyeUsb('/dev/bus/usb/001/001',backend='rust')
            opened.assert_not_called()

    def test_c_codec_failure_preserves_output_and_supports_aliasing(self):
        output=C.create_string_buffer(b'x'*22);written=C.c_size_t(999)
        self.assertEqual(library().srl_tracker_clock_codec(2,C.c_char_p(bytes(21)),21,output,22,C.byref(written)),1)
        self.assertEqual(output.raw,b'x'*22+b'\0');self.assertEqual(written.value,999)
        raw=bytearray(22);struct.pack_into('<II',raw,12,0xffffffff,0xffffffff);C.memmove(output,bytes(raw),22)
        self.assertEqual(library().srl_tracker_clock_codec(2,output,22,output,22,C.byref(written)),0)
        self.assertEqual(struct.unpack_from('<Q',output.raw)[0],0xffffffff*1000001)
