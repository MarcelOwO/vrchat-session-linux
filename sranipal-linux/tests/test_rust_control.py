"""Native control boundaries and session-scoped codec selection, without devices."""
import ctypes as C
import concurrent.futures
import os
import struct
import unittest
from unittest.mock import patch
from sranipal_linux.rust_library import default_library
from sranipal_linux.rust_control import library,transform,uint_args
from sranipal_linux.control_backend import control_backend,use_control_backend
from sranipal_linux import tobii_commands as c
from sranipal_linux.calibration import CalibrationSession,CalibrationReply,CalibrationState
from sranipal_linux.calibration_results import MAX_BLOB_BYTES,decode_calibration_result
from sranipal_linux.tobii_protocol import ServiceMessage
from sranipal_linux.device_properties import decode_device_property
from sranipal_linux.tracker_properties import tracker_text_fields
from sranipal_linux.ppu_access import ppu_authorization
from sranipal_linux.eye_capture import Packet,authorization_response,ProtocolError

def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
def uint(n,tag=2):return typed(tag,struct.pack('>I',n))
def blob(data,tag=0x15):return typed(tag,struct.pack('>I',len(data))+data)
def field(n,text):return uint(0x22710,5)+uint(n)+blob(text,20)

@unittest.skipUnless(default_library().is_file(),'Build the Rust library first')
class RustControlTests(unittest.TestCase):
    def test_calibration_blob_boundary_and_status_short_circuit(self):
        data=bytes(MAX_BLOB_BYTES)
        for backend in ('python','rust'):
            command=c.calibration_apply(1,data,backend=backend)
            self.assertEqual(len(command.encode(backend=backend)),1024*1024)
            self.assertEqual(decode_calibration_result(CalibrationReply(1,1100,0,command.payload),backend=backend).blob,data)
            result=decode_calibration_result(CalibrationReply(1,1100,19,b'invalid'),backend=backend)
            self.assertEqual((result.status,result.blob),(19,None))
            with self.assertRaises(ValueError):c.calibration_apply(1,data+b'0',backend=backend)
            with self.assertRaises(ValueError):c.calibration_apply(1,b'',backend=backend)

    def test_exact_coordinate_and_frequency_boundaries(self):
        for value in (-2**21,-0.,0.,2**21-0.125):
            a=c.calibration_point(1,(value,0),backend='python');b=c.calibration_point(1,(value,0),backend='rust')
            self.assertEqual(a,b)
        for bad in (2**21,-2**21-1,float('nan'),float('inf'),True):
            with self.assertRaises(ValueError):c.calibration_point(1,(bad,0),backend='rust')
        for hz in (2**-16,120.,32768-2**-9):
            self.assertEqual(c.output_frequency_set(1,hz,backend='python'),c.output_frequency_set(1,hz,backend='rust'))
        for bad in (0.,2**-17,32768.,float('nan')):
            with self.assertRaises(ValueError):c.output_frequency_set(1,bad,backend='rust')

    def test_auth_profiles_keep_reply_fields_and_bounds(self):
        for size in (0,1,4096,4097):
            body=uint(31)+uint(17)+blob(bytes(size));packet=Packet(0,0x52,9,1900,body,b'\0\0')
            self.assertEqual(ppu_authorization(10,body,backend='python'),ppu_authorization(10,body,backend='rust'))
            for profile in ('revision','platform-service'):
                if size>4096 or (size==0 and profile=='revision'):
                    with self.assertRaises(ProtocolError):authorization_response(packet,10,response_profile=profile,backend='rust')
                else:self.assertEqual(authorization_response(packet,10,response_profile=profile,backend='python'),authorization_response(packet,10,response_profile=profile,backend='rust'))

    def test_all_tracker_truncations_and_arena_capacity(self):
        data=field(1,b'true')+field(8,b'last\0ignored')
        for backend in ('python','rust'):
            self.assertEqual(tracker_text_fields(data,backend=backend),((1,'true'),(8,'last')))
            for n in range(1,len(data)):
                if n==len(field(1,b'true')):continue
                with self.assertRaises(ValueError):tracker_text_fields(data[:n],backend=backend)
            self.assertEqual(len(tracker_text_fields(field(0,b'')*82,backend=backend)),82)
            with self.assertRaises(ValueError):tracker_text_fields(field(0,b'')*83,backend=backend)

    def test_frequency_decoder_consumes_beyond_retained_ten(self):
        payload=typed(0x18,struct.pack('>I',20)+b''.join(struct.pack('>i',x*65536) for x in range(20)))
        for backend in ('python','rust'):
            result=decode_device_property(ServiceMessage(0x52,1,0,1630,0,payload),backend=backend)
            self.assertEqual(result,tuple(float(i) for i in range(10)))
            with self.assertRaises(ValueError):decode_device_property(ServiceMessage(0x52,1,0,1630,0,payload[:-1]),backend=backend)

    def test_ffi_bounds_aliasing_and_transactional_errors(self):
        output=C.create_string_buffer(1024);C.memset(output,90,1024);written=C.c_size_t(777)
        data=uint_args(1001);args=[1,1915,0,C.c_char_p(data),len(data),output,1024,C.byref(written)]
        for index,value,status in [(3,None,1),(4,2**63,1),(5,None,1),(6,1,1),(7,None,1)]:
            bad=args.copy();bad[index]=value;self.assertEqual(library().srl_control_transform(*bad),status)
            self.assertEqual(output.raw,b'Z'*1024);self.assertEqual(written.value,777)
        bad=args.copy();bad[4]=3
        self.assertEqual(library().srl_control_transform(*bad),10)
        self.assertEqual(output.raw,b'Z'*1024);self.assertEqual(written.value,777)
        C.memmove(output,data,len(data));args[3]=output
        self.assertEqual(library().srl_control_transform(*args),0);self.assertEqual(output.raw[:written.value],uint(1001))
        saved=output.raw;args[7]=C.cast(output,C.POINTER(C.c_size_t))
        self.assertEqual(library().srl_control_transform(*args),1);self.assertEqual(output.raw,saved)

    def test_native_rejects_invalid_selection_before_any_output(self):
        for args in (uint_args(0x505,2,1,1),uint_args(0x505,257),uint_args(0xffff,0)):
            with self.assertRaises(ValueError):transform(1,1220,args)
        with self.assertRaises(ValueError):transform(1,1210,uint_args(0x503))
        self.assertEqual(transform(1,1220,uint_args(0x505,0)),uint(0x505)+typed(0x17,bytes(4)))

    def test_scoped_backend_is_nested_thread_local_and_restored_after_errors(self):
        with patch.dict(os.environ,SRANIPAL_LINUX_WIRE='python'):
            with use_control_backend('rust'):
                self.assertEqual(control_backend(),'rust')
                with concurrent.futures.ThreadPoolExecutor(1) as pool:self.assertEqual(pool.submit(control_backend).result(),'python')
                with self.assertRaises(RuntimeError):
                    with use_control_backend('python'):
                        self.assertEqual(control_backend(),'python');raise RuntimeError('test')
                self.assertEqual(control_backend(),'rust')
            self.assertEqual(control_backend(),'python')

    def test_calibration_rejection_never_advances_state_and_backend_is_fixed(self):
        for backend,opposite in [('rust','python'),('python','rust')]:
            session=CalibrationSession(clock=lambda:0.,backend=backend)
            with patch.dict(os.environ,SRANIPAL_LINUX_WIRE=opposite):
                self.assertEqual(session.backend,backend)
                command=session.start();session.accept(CalibrationReply(command.message_id,command.opcode,7,b'bad'))
                self.assertEqual(session.state,CalibrationState.IDLE)
                command=session.start();session.accept(CalibrationReply(command.message_id,command.opcode,0))
                self.assertEqual(session.state,CalibrationState.ACTIVE)
                before=session.pending
                with self.assertRaises(ValueError):session.collect((float('nan'),0))
                self.assertIs(session.pending,before);self.assertEqual(session.state,CalibrationState.ACTIVE)

    def test_eye_session_builders_and_replies_follow_link_selection(self):
        from test_eye_session import Link
        from sranipal_linux.eye_session import EyeSession
        for backend,opposite in [('rust','python'),('python','rust')]:
            link=Link();link.wire_backend=backend
            with patch.dict(os.environ,SRANIPAL_LINUX_WIRE=opposite),patch('sranipal_linux.rust_control.transform',wraps=transform) as spy:
                session=EyeSession(link,response_profile='platform-service')
                session.start();session.accept(link.reply(uint(65544)))
                self.assertEqual([c.opcode for c in link.commands],[1000,1600])
                self.assertEqual([(a.args[0],a.args[1]) for a in spy.call_args_list],
                                 [(1,1000),(2,1000),(1,1600)] if backend=='rust' else [])

    def test_platform_calibration_owner_preserves_final_result_when_releasing_native_handle(self):
        from sranipal_linux.calibration import CalibrationError
        from sranipal_linux.eye_session import EyeSession, SessionState
        from test_eye_session import Link

        for ending in ('fail', 'close'):
            with self.subTest(ending=ending):
                link = Link()
                link.wire_backend = 'rust'
                session = EyeSession(link, response_profile='platform-service', streams=(0x505,))
                self.addCleanup(session.close)
                session.protocol_version = 0x10008
                session.state = SessionState.STREAMING
                cal = session.calibration
                command = session.calibrate('retrieve')
                owner = cal._native
                if ending == 'fail':
                    session.fail()
                    self.assertEqual(cal.state, CalibrationState.IDLE)
                    with self.assertRaisesRegex(CalibrationError, 'profile retrieval ended'):
                        cal.reply_for(command.message_id, command.opcode)
                else:
                    session.close()
                    self.assertEqual(cal.state, CalibrationState.DISCONNECTED)
                self.assertIsNone(cal.pending)
                self.assertTrue(link.closed)
                with self.assertRaisesRegex(RuntimeError, 'closed'):
                    owner.snapshot()
                session.close()
                self.assertEqual(cal.generation, 1)

    def test_startup_metadata_is_retired_on_stop_rejection_and_transport_failure(self):
        from sranipal_linux.eye_session import EyeSession, EyeSessionError, SessionState
        from test_eye_session import Link, unit

        for ending in ('close', 'rejected', 'lost-write'):
            with self.subTest(ending=ending):
                link = Link()
                link.wire_backend = 'rust'
                session = EyeSession(link, response_profile='platform-service', streams=(0x505,))
                self.addCleanup(session.close)
                session.start()
                session.accept(link.reply(uint(65544)))
                session.accept(link.reply(uint(0) * 3))
                owner = session._startup_metadata
                self.assertIsNotNone(owner)
                if ending == 'close':
                    wrong_id = ServiceMessage(0x52, 999, 0, 1420, 0, unit())
                    with self.assertRaisesRegex(EyeSessionError, 'Unrelated'):
                        session.accept(wrong_id)
                    self.assertEqual(session.state, SessionState.UNIT_INFO)
                    session.close()
                elif ending == 'rejected':
                    with self.assertRaisesRegex(EyeSessionError, 'Device rejected'):
                        session.accept(link.reply(status=17))
                    self.assertEqual(session.state, SessionState.FAILED)
                else:
                    with patch.object(link, 'request', side_effect=OSError('lost write')):
                        with self.assertRaisesRegex(OSError, 'lost write'):
                            session.accept(link.reply(unit()))
                    self.assertEqual(session.state, SessionState.FAILED)
                    self.assertEqual(session.unit_info['serial'], 'serial')
                self.assertTrue(link.closed)
                self.assertIsNone(session._startup_metadata)
                with self.assertRaisesRegex(RuntimeError, 'closed'):
                    owner.accept(1420, b'')
