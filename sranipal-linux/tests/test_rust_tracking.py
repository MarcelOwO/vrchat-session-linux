"""Rust measurement/clock migration, ABI preservation and offline integration."""
import ctypes as C
from itertools import count
import os
import random
import struct
import unittest
from unittest.mock import Mock, patch

from sranipal_linux import eye_measurements as m
from sranipal_linux.clock_encoding import encode_clock_words, decode_clock_words, linux_sdk_clock
from sranipal_linux.frames import SingleEye, Verbose
from sranipal_linux.rust_tracking import convert, library, default_library, SIZES
from sranipal_linux.tobii_wearable import WearableField as Field, DecodeError
from sranipal_linux.wearable_clock import wearable_clock_metadata


@unittest.skipUnless(default_library().is_file(), 'Build the Rust numerical library to test its backend')
class RustTrackingTests(unittest.TestCase):
    def test_complete_records_match_python_including_flags_padding_and_slots(self):
        rng=random.Random(0x72)
        functions={1:m.engine_eye_from_service,2:m.engine_wearable_from_service,
                   3:m.htc_callback_from_engine,4:m.single_eye_from_wearable,5:m.verbose_from_htc_callback}
        for kind,function in functions.items():
            input_size,output_size=SIZES[kind]
            for index in range(150):
                source=bytearray(rng.randbytes(input_size));initial=rng.randbytes(output_size)
                if kind in (2,3):struct.pack_into('<I',source,0xf0 if kind==2 else 0xe8,index%11)
                if kind==4:initial=SingleEye.from_buffer_copy(initial)
                if kind==5:initial=Verbose.from_buffer_copy(initial)
                kwargs={'clock_offset':rng.randrange(-(1<<63),1<<63)} if kind==3 else {}
                expected=function(source,initial=initial,backend='python',**kwargs)
                actual=function(source,initial=initial,backend='rust',**kwargs)
                self.assertEqual(bytes(actual),bytes(expected),(kind,index))
        # Fused conversion has independent retained HTC and SDK destinations.
        for index in range(150):
            source=bytearray(rng.randbytes(252));struct.pack_into('<I',source,0xf0,index%11)
            initial=rng.randbytes(460);offset=rng.randrange(-(1<<63),1<<63)
            engine=m.engine_wearable_from_service(source,backend='python')
            htc=m.htc_callback_from_engine(engine,clock_offset=offset,initial=initial[:260],backend='python')
            verbose=m.verbose_from_htc_callback(htc[:252],Verbose.from_buffer_copy(initial[260:]),backend='python')
            self.assertEqual(convert(6,source,initial,offset=offset),htc+bytes(verbose))
            self.assertEqual(convert(7,source[:16],offset=offset),htc[:24])

    def test_c_boundary_canaries_rejections_and_overlapping_buffers(self):
        lib=library()
        for kind,(input_size,output_size) in SIZES.items():
            source=(C.c_ubyte*input_size)()
            guard=(C.c_ubyte*(output_size+2))(*([0xa5]*(output_size+2)))
            target=C.byref(guard,1)
            args=(kind,source,input_size,0,target,output_size)
            for index,value in ((0,0),(0,8),(1,None),(2,input_size-1),(4,None),(5,output_size+1)):
                bad=list(args);bad[index]=value
                self.assertEqual(lib.srl_tracking_convert(*bad),1)
                self.assertEqual(bytes(guard),b'\xa5'*(output_size+2))
            if kind in (2,3,6):
                at=0xe8 if kind==3 else 0xf0
                source[at]=11
                self.assertEqual(lib.srl_tracking_convert(*args),2)
                self.assertEqual(bytes(guard),b'\xa5'*(output_size+2))
                source[at]=0
            self.assertEqual(lib.srl_tracking_convert(*args),0)
            self.assertEqual((guard[0],guard[-1]),(0xa5,0xa5))
            # Source starts inside the output; compare with pre-call snapshots.
            overlap=(C.c_ubyte*(max(output_size,input_size+1)+2))()
            for i in range(len(overlap)):overlap[i]=i%251
            src=C.byref(overlap,2);dst=C.byref(overlap,1)
            if kind in (2,3,6):
                at=0xe8 if kind==3 else 0xf0
                for i in range(4):overlap[2+at+i]=0
            expected=convert(kind,bytes(overlap[2:2+input_size]),bytes(overlap[1:1+output_size]),offset=-1)
            self.assertEqual(lib.srl_tracking_convert(kind,src,input_size,-1,dst,output_size),0)
            self.assertEqual(bytes(overlap[1:1+output_size]),expected)
        self.assertEqual(lib.srl_clock_decode(1<<20,0),(1<<64)-1)

    def test_metadata_boundaries_partial_fields_and_duplicate_order(self):
        for stamp in (0,1,(1<<32)-1,1<<32,(1<<63)-1,1<<63,(1<<64)-1):
            for offset in (-(1<<63),-1000,-1,0,1,1000,(1<<63)-1):
                fields=(Field(1,stamp),Field(14,0xffffffff),Field(15,3),Field(15,8))
                rust=wearable_clock_metadata(fields,offset=offset,backend='rust')
                self.assertEqual(rust,wearable_clock_metadata(fields,offset=offset,backend='python'))
                self.assertEqual(rust.offset_us,offset)
                self.assertEqual(rust.source_frame,8)
        partial=wearable_clock_metadata((Field(1,0),Field(15,1)),offset=-1,allow_partial=True,backend='rust')
        self.assertIsNone(partial.secondary)
        self.assertEqual(partial.htc_timestamp_div1000,4294967)
        for fields in ((),(Field(1,True),Field(15,0)),(Field(1,0),Field(15,-1)),(Field(1,1<<64),Field(15,0))):
            with self.assertRaises(DecodeError):wearable_clock_metadata(fields,offset=0,allow_partial=True,backend='rust')
        for value in (True,1.,-(1<<63)-1,1<<63):
            with self.assertRaises(ValueError):wearable_clock_metadata((),offset=value,backend='rust')

    def test_clock_words_and_unbounded_linux_clock_contract(self):
        for value in (-(1<<63),-1,0,1,(1<<20)-1,1<<20,(1<<40)-1,1<<40,(1<<63)-1):
            words=encode_clock_words(value,backend='rust')
            self.assertEqual(words,encode_clock_words(value,backend='python'))
            self.assertEqual(decode_clock_words(*words,backend='rust'),value&((1<<40)-1))
        for value in (True,1.,-(1<<63)-1,1<<63):
            with self.assertRaises(ValueError):encode_clock_words(value,backend='rust')
        for words in ((True,0),(-1,0),(0,1<<20),(0.,1)):
            with self.assertRaises(ValueError):decode_clock_words(*words,backend='rust')
        for value in (0,999,1000,(1<<40)*1000-1,(1<<40)*1000,1<<64,(1<<128)+1001):
            clock=Mock(return_value=value)
            self.assertEqual(linux_sdk_clock(clock_ns=clock,backend='rust'),(value//1000)&((1<<40)-1))
            clock.assert_called_once_with()
        for value in (True,-1,1.):
            with self.assertRaises(ValueError):linux_sdk_clock(clock_ns=lambda:value,backend='rust')

    def test_high_level_projection_preserves_partial_provenance_and_uses_fused_call(self):
        from test_eye_measurements import EyeMeasurementTests
        fields=EyeMeasurementTests().fields()+tuple(Field(k,v) for k,v in {
            14:9,15:42,18:(.1,.2,.3),19:1,20:(5.,6.,7.),21:1,26:1,27:1,28:1,29:750.}.items())
        for omit in (None,3,6,7,11,13,14,16,17,19,21,28,29):
            selected=tuple(f for f in fields if f.field_id!=omit)
            expected=m.htc_sample_from_wearable(selected,clock_offset=-123,allow_partial=True,backend='python')
            with patch('sranipal_linux.rust_tracking.convert',wraps=convert) as calls:
                actual=m.htc_sample_from_wearable(selected,clock_offset=-123,allow_partial=True,backend='rust')
            self.assertEqual(actual,expected)
            self.assertEqual([c.args[0] for c in calls.call_args_list],[6])
        self.assertEqual(m.measurements_from_wearable(fields,backend='rust'),m.measurements_from_wearable(fields,backend='python'))
        for function,record,initial in ((m.single_eye_from_wearable,bytes(72),bytes(48)),
                                        (m.verbose_from_htc_callback,bytes(252),bytes(200))):
            with self.assertRaises(TypeError):function(record,initial,backend='rust')

    def test_session_and_mailbox_keep_selected_backend_through_environment_changes(self):
        from test_eye_session import Link
        from test_readout import wearable_message, uint
        from sranipal_linux.eye_session import EyeSession,SessionState
        from sranipal_linux.tobii_protocol import decode_service_message,ServiceMessage
        from sranipal_linux.tobii_link import UsbServiceMessage
        from sranipal_linux.eye_mailbox import HtcMeasurementMailbox
        payload=bytearray(decode_service_message(wearable_message()).payload)
        struct.pack_into('>I',payload,5,(16<<16)|0xbb8)
        payload+=uint(0x20bb9,5)+uint(15)+uint(123)
        packet=UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x505,0,bytes(payload)))
        with patch.dict(os.environ,SRANIPAL_LINUX_TRACKING_NUMERICS='rust'):
            session=EyeSession(Link(),response_profile='revision',allow_partial_measurements=True)
            mailbox=HtcMeasurementMailbox()
        session.state=SessionState.STREAMING;session.subscribed=[0x505];session.time_sync.offset=-10
        with patch.dict(os.environ,SRANIPAL_LINUX_TRACKING_NUMERICS='invalid'),patch(
                'sranipal_linux.rust_tracking.convert',wraps=convert) as calls:
            sample=session.decode_timed_htc_sample(packet)
            self.assertEqual(sample.source_frame,123)
            self.assertEqual(sample.source_timestamp_div1000,(123456789-10)//1000)
            self.assertEqual([c.args[0] for c in calls.call_args_list],[6])
            self.assertEqual(session.decode_event(packet).source_timestamp,123456789)
            self.assertEqual(session.decode_verbose_event(packet).source_timestamp,123456789)
            initial=Verbose();initial.combined.convergence_valid=1;initial.combined.convergence_mm=77
            mailbox.ring[0]=m.HtcCallbackSample(0,0,bytes(initial))
            mailbox.callback(bytes(252));self.assertTrue(mailbox.worker_step())
            status,read=mailbox.consume()
            self.assertEqual(status,0)
            self.assertEqual(read.verbose.combined.convergence_mm,77)

    def test_preflight_rejects_bad_selection_or_library_before_device_or_host_setup(self):
        from test_eye_service_cli import CliTests
        from sranipal_linux.eye_service_cli import _run_once
        from sranipal_linux.runtime_host import RuntimeHost
        for env,error in (({'SRANIPAL_LINUX_TRACKING_NUMERICS':'invalid'},ValueError),
                          ({'SRANIPAL_LINUX_TRACKING_NUMERICS':'rust',
                            'SRANIPAL_LINUX_RUST_LIBRARY':'/missing-tracking-library.so'},OSError)):
            with patch.dict(os.environ,env):
                with self.assertRaises(error):RuntimeHost(object())
                transport=Mock(side_effect=AssertionError('device opened'))
                with self.assertRaises(error):_run_once(CliTests().args(),transport_factory=transport,pipeline_factory=object)
                transport.assert_not_called()

    def test_cli_passes_the_preflight_selection_to_continuous_session(self):
        from test_eye_service_cli import CliTests,Transport,Link,Session,Service
        from sranipal_linux.eye_service_cli import _run_once
        ticks=count()
        with patch.dict(os.environ,SRANIPAL_LINUX_TRACKING_NUMERICS='rust'):
            status=_run_once(CliTests().args(),transport_factory=Transport,pipeline_factory=object,
                link_factory=Link,session_factory=Session,service_factory=Service,clock=lambda:next(ticks)*.05)
        self.assertEqual(status,0)
        self.assertEqual(Service.instance.session.options['tracking_backend'],'rust')
        self.assertIn('stop',Service.instance.calls)
