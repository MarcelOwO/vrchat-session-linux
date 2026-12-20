import struct
import hashlib
import hmac
import unittest
from types import SimpleNamespace
from sranipal_linux.eye_session import EyeSession,EyeSessionError,SessionState,EYE_RUNTIME_FIELDS
from sranipal_linux.calibration import CalibrationError
from sranipal_linux.tobii_protocol import ServiceMessage
from sranipal_linux.tobii_link import ServiceLink,wrap_service_message

def uint(value):return b'\x02'+struct.pack('>II',4,value)
def blob(value):return b'\x15'+struct.pack('>II',len(value)+4,len(value))+value
def unit():
    return b''.join(b'\x14'+struct.pack('>II',len(x)+4,len(x))+x for x in (b'serial',b'model',b'line',b'firmware'))
def tracker_property(field=0, value=b'VR'):
    return struct.pack('>BIIBIIBII', 5, 4, 0x22710, 2, 4, field, 20, 4+len(value), len(value)) + value

class Link:
    def __init__(self):self.commands=[];self.closed=False
    def request(self,builder):
        command=builder(len(self.commands)+1);command.encode();self.commands.append(command);return command
    def close(self):self.closed=True
    def reply(self,payload=b'',status=0):
        c=self.commands[-1];return ServiceMessage(0x52,c.message_id,0,c.opcode,status,payload)

class EyeSessionTests(unittest.TestCase):
    def test_platform_feature_reply_preserves_challenge_fields_before_subscribing(self):
        for feature, slot, challenge in ((1001, 3, b'challenge'), (77, 0xffffffff, b'')):
            with self.subTest(feature=feature, slot=slot):
                link = Link()
                session = EyeSession(link, response_profile='platform-service', streams=(0x505, 0x50b))
                session.start()
                for payload in (uint(65544), uint(0)*3, unit(), tracker_property(), b''):
                    session.accept(link.reply(payload))
                self.assertEqual(link.commands[-1].opcode, 1220)
                session.accept(link.reply())  # Gaze precedes image authorization.
                request = link.commands[-1]
                self.assertEqual(request.opcode, 1900)
                self.assertEqual(request.payload[:9], uint(1001))
                session.accept(link.reply(uint(feature)+uint(slot)+blob(challenge)))
                digest = hmac.new(bytes.fromhex('70f05ecf0a28660cad5a6985aa9f8582'), challenge, hashlib.md5).digest()
                self.assertEqual(link.commands[-1].opcode, 1911)
                self.assertEqual(link.commands[-1].payload,
                                 uint(feature)+uint(slot)+blob(digest)+blob(bytes.fromhex('9930c7981993da873ade2b0a6219eb31')))
                self.assertEqual(session.state, SessionState.AUTHORIZING)
                self.assertEqual([c.payload[:9] for c in link.commands if c.opcode == 1220], [uint(0x505)])
                session.accept(link.reply())
                self.assertEqual(session.state, SessionState.SUBSCRIBING)
                self.assertEqual(link.commands[-1].opcode, 1220)

    def test_platform_feature_denial_does_not_subscribe(self):
        for stage in (1900, 1911):
            with self.subTest(stage=stage):
                link = Link()
                session = EyeSession(link, response_profile='platform-service', streams=(0x50b,))
                session.start()
                for payload in (uint(65544), uint(0)*3, unit(), tracker_property(), b''):
                    session.accept(link.reply(payload))
                if stage == 1911:
                    session.accept(link.reply(uint(1001)+uint(3)+blob(b'challenge')))
                with self.assertRaises(EyeSessionError):
                    session.accept(link.reply(status=0x20000505))
                self.assertTrue(link.closed)
                self.assertEqual(session.state, SessionState.FAILED)
                self.assertNotIn(1220, [c.opcode for c in link.commands])

    def test_wearable_fallback_is_limited_to_explicit_image_denial_after_gaze_acceptance(self):
        for stream,status,payload in ((0x505,0x20000505,b''),(0x50b,17,b''),(0x50b,0x20000505,b'bad')):
            link = Link()
            session = EyeSession(link,response_profile='platform-service',streams=(0x505,0x50b),
                                 allow_wearable_fallback=True)
            session._subscribe_current()
            if stream == 0x50b:
                session.accept(link.reply())
                session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')))
                session.accept(link.reply())
            with self.subTest(stream=stream,status=status,payload=payload),self.assertRaises(EyeSessionError):
                session.accept(link.reply(payload,status=status))
                self.assertEqual(link.commands[-1].opcode, 1915)
                session.accept(link.reply())
            self.assertTrue(link.closed)
            self.assertIsNone(session.image_subscription_error)
        link = Link()
        session = EyeSession(link,response_profile='platform-service',streams=(0x505,0x50b),allow_wearable_fallback=True)
        session._subscribe_current()
        session.accept(link.reply())
        session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')))
        session.accept(link.reply());session.accept(link.reply());session.accept(link.reply())
        self.assertEqual(session.state,SessionState.STREAMING)
        self.assertEqual(session.subscribed,[0x505,0x50b])
        self.assertIsNone(session.image_subscription_error)

    def test_subscription_rejection_and_expiry_identify_the_pending_stream(self):
        class TimedLink(Link):
            def poll(self,deadline):
                return SimpleNamespace(expired_requests=(self.commands[-1],), responses=(), events=())
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                link = TimedLink()
                session = EyeSession(link,response_profile='platform-service',streams=(0x505,0x50b))
                session._subscribe_current()
                session.accept(link.reply())
                session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')))
                session.accept(link.reply())
                detail = f'subscribing, opcode 1220, request 4, stream 0x50b'
                if timeout:session.poll(1)
                else:session.accept(link.reply(status=7))
                self.assertFalse(link.closed)
                self.assertEqual(link.commands[-1].opcode, 1915)
                with self.assertRaisesRegex(EyeSessionError, detail):
                    session.accept(link.reply())
                self.assertTrue(link.closed)
                self.assertIsNone(session.pending)
                self.assertEqual(len(link.commands), 5)

    def test_tracker_state_query_is_explicit_and_does_not_reconcile(self):
        class QueryLink(Link):
            def poll(self,deadline):return self.batch
        link=QueryLink();session=EyeSession(link,response_profile='platform-service');session.state=SessionState.STREAMING
        from sranipal_linux.calibration import CalibrationState
        session.calibration.state=CalibrationState.UNCERTAIN
        command=session.query_tracker_state();self.assertEqual(command.opcode,1490)
        with self.assertRaises(EyeSessionError):session.query_tracker_state()
        with self.assertRaises(EyeSessionError):session.calibrate('stop')
        body=(struct.pack('>BIIBIIBII',5,4,0x22710,2,4,8,0x14,9,5)+b'false')
        reply=ServiceMessage(0x52,command.message_id,0,1490,0,body)
        link.batch=SimpleNamespace(responses=((None,reply),),expired_requests=(),events=())
        self.assertEqual(session.poll(1),())
        self.assertFalse(session.tracker_state_result.calibration_active)
        self.assertIsNone(session.device_calibration_active)
        self.assertEqual(session.calibration.state,CalibrationState.UNCERTAIN)
        session.close();self.assertIsNone(session.tracker_state_result)

    def test_tracker_state_timeout_and_error_do_not_end_tracking(self):
        class QueryLink(Link):
            def poll(self,deadline):return self.batch
        link=QueryLink();session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        command=session.query_tracker_state()
        link.batch=SimpleNamespace(responses=(),expired_requests=(command,),events=())
        session.poll(1);self.assertIn('timed out',session.tracker_state_error)
        self.assertEqual(session.state,SessionState.STREAMING)
        command=session.query_tracker_state()
        link.batch=SimpleNamespace(responses=((None,link.reply(status=7)),),expired_requests=(),events=())
        session.poll(1);self.assertIn('failed',session.tracker_state_error)
        self.assertIsNone(session.tracker_state_result);self.assertEqual(session.state,SessionState.STREAMING)
        session.close()

    def test_platform_unit_identity_uses_windows_c_string_boundaries(self):
        for expected, matches in (('serial', True), ('other', False)):
            link = Link()
            session = EyeSession(link, response_profile='platform-service', expected_unit_serial=expected)
            session.start()
            session.accept(link.reply(uint(65544)))
            session.accept(link.reply(uint(0) + uint(0) + uint(0)))
            values = (b'serial\0ignored', b'm' * 63 + b'X', b'line', b'v1\0')
            payload = b''.join(struct.pack('>BII', 20, len(value) + 4, len(value)) + value for value in values)
            if matches:
                session.accept(link.reply(payload))
                self.assertEqual(session.unit_info, dict(serial='serial', model='m'*63, line='line', firmware='v1'))
                self.assertEqual(link.commands[-1].opcode, 1330)
                session.accept(link.reply(tracker_property()))
                self.assertEqual(link.commands[-1].opcode, 1490)
                session.accept(link.reply())
                self.assertEqual(link.commands[-1].opcode, 1220)
            else:
                with self.assertRaisesRegex(EyeSessionError, 'does not match'):
                    session.accept(link.reply(payload))
                self.assertEqual(link.commands[-1].opcode, 1420)

    def test_unit_serial_mismatch_stops_before_authorization(self):
        link=Link();session=EyeSession(link,response_profile='revision',expected_unit_serial='other')
        session.start();session.accept(link.reply(uint(65544)))
        with self.assertRaisesRegex(EyeSessionError,'does not match'):
            session.accept(link.reply(unit()))
        self.assertEqual([c.opcode for c in link.commands],[1000,1420])
        self.assertTrue(link.closed);self.assertEqual(session.state,SessionState.FAILED)
        self.assertIsNone(session.unit_info)

    def test_expected_unit_serial_allows_matching_authorization(self):
        link=Link();session=EyeSession(link,response_profile='revision',expected_unit_serial='serial')
        session.start();session.accept(link.reply(uint(65544)));session.accept(link.reply(unit()))
        self.assertEqual(link.commands[-1].opcode,1900)
        self.assertEqual(session.unit_info['serial'],'serial')
        session.close()

    def test_invalid_expected_serial_rejected_before_io(self):
        for serial in ('', 'a\0b', 'ä', 'a'*4097, 2):
            link=Link()
            with self.assertRaises(ValueError):EyeSession(link,response_profile='revision',expected_unit_serial=serial)
            self.assertEqual(link.commands,[])
    def test_calibration_state_notifications_are_observations_not_request_results(self):
        from sranipal_linux.tobii_link import UsbServiceMessage
        class EventLink(Link):
            def poll(self,deadline):return SimpleNamespace(responses=(),expired_requests=(),events=self.events)
        link=EventLink();session=EyeSession(link,response_profile='revision')
        session.state=SessionState.STREAMING
        session.calibrate('start');self.assertEqual(session.calibration.state.value,'waiting')
        link.events=(UsbServiceMessage(0,ServiceMessage(0x53,0,0,1040,0,b'')),)
        self.assertEqual(session.poll(1),())
        self.assertTrue(session.device_calibration_active)
        self.assertEqual(session.calibration.state.value,'waiting')
        link.events=(UsbServiceMessage(0,ServiceMessage(0x53,0,0,1050,0,b'')),)
        session.poll(1)
        self.assertFalse(session.device_calibration_active)
        self.assertEqual(session.calibration_notification_sequence,2)
        self.assertEqual(session.calibration.state.value,'waiting')
        session.close();self.assertIsNone(session.device_calibration_active)

    def test_power_save_and_paused_notifications_are_separate_observations(self):
        from sranipal_linux.tobii_link import UsbServiceMessage
        class EventLink(Link):
            def poll(self,deadline):return SimpleNamespace(responses=(),expired_requests=(),events=self.events)
        link=EventLink();session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        def event(opcode,body=b''):
            return UsbServiceMessage(0,ServiceMessage(0x53,0,0,opcode,0,body))
        link.events=(event(3020),event(3110,uint(1)))
        self.assertEqual(session.poll(1),())
        self.assertTrue(session.power_save_active);self.assertTrue(session.device_paused)
        self.assertEqual(session.state,SessionState.STREAMING)
        link.events=(event(3030),event(3110,uint(0)))
        session.poll(1);self.assertFalse(session.power_save_active);self.assertFalse(session.device_paused)
        self.assertEqual(session.drain_auxiliary_events(),())
        session.close();self.assertIsNone(session.power_save_active);self.assertIsNone(session.device_paused)

    def test_frequency_events_do_not_complete_an_explicit_device_query(self):
        from sranipal_linux.tobii_link import UsbServiceMessage
        class EventLink(Link):
            def poll(self,deadline):return SimpleNamespace(responses=(),expired_requests=(),events=self.events)
        link=EventLink()
        session=EyeSession(link,response_profile='platform-service')
        session.state=SessionState.STREAMING
        query=session.query_device_property('output_frequency')
        def frequency(raw):
            return UsbServiceMessage(0,ServiceMessage(0x4e,query.message_id,0,1640,0,struct.pack('>BIi',3,4,raw)))
        link.events=(frequency(60<<16),frequency((119<<16)+32768))
        self.assertEqual(session.poll(1),())
        self.assertEqual(session.notified_output_frequency,119.5)
        pair=struct.pack('>BII',5,4,0x22af8)+uint(444)+uint(90)
        link.events=(UsbServiceMessage(0,ServiceMessage(0x4e,query.message_id,0,1680,0,pair)),)
        self.assertEqual(session.poll(1),())
        self.assertEqual(session.notified_output_frequency,90.)
        self.assertEqual(session.device_property_pending,('output_frequency',query.message_id,query.opcode))
        self.assertNotIn('output_frequency',session.device_properties)
        self.assertEqual(session.drain_auxiliary_events(),())
        session.close()
        self.assertIsNone(session.notified_output_frequency)

    def test_invalid_pause_value_preserves_last_observation_and_continues(self):
        from sranipal_linux.tobii_link import UsbServiceMessage
        class EventLink(Link):
            def poll(self,deadline):
                return SimpleNamespace(responses=(),expired_requests=(),events=self.events)
        link=EventLink()
        session=EyeSession(link,response_profile='revision')
        session.state=SessionState.STREAMING
        session.subscribed=[0x505]
        def event(opcode,body):
            return UsbServiceMessage(0,ServiceMessage(0x53,0,0,opcode,0,body))
        gaze=event(0x505,b'')
        link.events=(event(3110,uint(1)),event(3110,uint(2)),gaze)
        self.assertEqual(session.poll(1),(gaze,))
        self.assertTrue(session.device_paused)
        self.assertEqual(session.rejected_pause_notifications,1)
        link.events=(event(3110,uint(0xffffffff)),event(3110,uint(0)))
        session.poll(1)
        self.assertFalse(session.device_paused)
        self.assertEqual(session.rejected_pause_notifications,2)
        self.assertEqual(session.state,SessionState.STREAMING)

    def test_nonstream_notifications_are_bounded_and_do_not_stop_tracking(self):
        from sranipal_linux.tobii_link import UsbServiceMessage
        class EventLink(Link):
            def poll(self,deadline):
                return SimpleNamespace(responses=(),expired_requests=(),events=tuple(self.events))
        link=EventLink();session=EyeSession(link,response_profile='revision')
        session.state=SessionState.STREAMING;session.subscribed=[0x505]
        notification=lambda index:UsbServiceMessage(0,ServiceMessage(0x53,0,0,9999,0,bytes([index])))
        stream=UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x505,0,b''))
        link.events=[notification(n) for n in range(70)]+[stream]
        self.assertEqual(session.poll(1),(stream,))
        self.assertEqual(session.state,SessionState.STREAMING)
        self.assertEqual(session.dropped_auxiliary_events,6)
        notifications=session.drain_auxiliary_events()
        self.assertEqual(len(notifications),64)
        self.assertEqual((notifications[0].message.payload,notifications[-1].message.payload),(b'\x06',b'\x45'))
        self.assertEqual(session.drain_auxiliary_events(),())
        self.assertEqual(session.auxiliary_event_bytes,0)
        session.close()

    def test_auxiliary_queue_has_an_aggregate_byte_budget(self):
        from sranipal_linux.tobii_link import UsbServiceMessage
        class EventLink(Link):
            def poll(self,deadline):return SimpleNamespace(responses=(),expired_requests=(),events=self.events)
        packet=UsbServiceMessage(0,ServiceMessage(0x53,0,0,9999,0,b'x'*600000))
        link=EventLink();link.events=(packet,packet)
        session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        self.assertEqual(session.poll(1),())
        self.assertEqual((len(session.auxiliary_events),session.dropped_auxiliary_events),(1,1))
        self.assertLessEqual(session.auxiliary_event_bytes,1024*1024)
        session.close();self.assertEqual(session.auxiliary_event_bytes,0)

    def test_unsubscribed_tracking_notification_is_diagnostic_not_a_frame(self):
        from sranipal_linux.tobii_link import UsbServiceMessage
        packet=UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x508,0,b''))
        class EventLink(Link):
            def poll(self,deadline):return SimpleNamespace(responses=(),expired_requests=(),events=(packet,))
        session=EyeSession(EventLink(),response_profile='revision')
        session.state=SessionState.STREAMING;session.subscribed=[0x505]
        self.assertEqual(session.poll(1),())
        self.assertEqual(session.drain_auxiliary_events(),(packet,))
        session.close()

    def test_platform_channel_closes_after_acknowledged_unsubscribe(self):
        class Transport:
            def __init__(self):self.reads=[];self.calls=[];self.closed=False
            def write(self,data,deadline):return len(data)
            def read(self,deadline):return self.reads.pop(0)
            def open_channel(self,channel,deadline):self.calls.append(('open',channel))
            def close_channel(self,channel,deadline):self.calls.append(('close',channel))
            def close(self):self.closed=True
        transport=Transport();link=ServiceLink(transport,platform_channel=0)
        link.open_platform_channel(1)
        session=EyeSession(link,response_profile='revision');session.start()
        def respond(opcode,identity,payload=b''):
            body=b'\0\0'+payload if payload else b''
            raw=struct.pack('>6I',0x52,identity,0,opcode,0,len(body))+body
            transport.reads.append(struct.pack('<II',1,len(raw)+8)+raw)
            session.poll(1)
        respond(1000,1,uint(65544));respond(1420,2,unit())
        respond(1900,3,uint(1001)+uint(0)+blob(b'challenge'));respond(1911,4)
        respond(1220,5);respond(1220,6);respond(1915,7)
        session.stop();respond(1230,8);respond(1230,9)
        self.assertEqual(session.state,SessionState.CLOSED)
        self.assertEqual(transport.calls,[('open',0),('close',0)])
        self.assertTrue(transport.closed)

    def test_explicit_runtime_fields_are_sent_with_each_subscription(self):
        from sranipal_linux.tobii_commands import stream_subscribe
        link=Link();selections={k:EYE_RUNTIME_FIELDS[k] for k in (0x508,0x505)}
        session=EyeSession(link,response_profile='revision',streams=(0x508,0x505),stream_fields=selections)
        selections[0x508]=(99,)
        session.start();session.accept(link.reply(uint(65544)));session.accept(link.reply(unit()))
        session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')));session.accept(link.reply())
        self.assertEqual(link.commands[-1],stream_subscribe(5,0x508,fields=EYE_RUNTIME_FIELDS[0x508]))
        session.accept(link.reply())
        self.assertEqual(link.commands[-1],stream_subscribe(6,0x505,fields=EYE_RUNTIME_FIELDS[0x505]))
        session.accept(link.reply());session.accept(link.reply())
        self.assertEqual(session.state,SessionState.STREAMING)

    def test_invalid_field_selection_fails_before_link_io(self):
        for fields in ({0x505:(1,1)},{0x508:(1,)},{0x505:(-1,)},'invalid'):
            link=Link()
            with self.assertRaises(ValueError):
                EyeSession(link,response_profile='revision',streams=(0x505,),stream_fields=fields)
            self.assertEqual(link.commands,[])

    def test_empty_service_profile_serializes_both_empty_vectors(self):
        from sranipal_linux.tobii_commands import stream_subscribe
        link=Link();session=EyeSession(link,response_profile='revision',streams=(0x508,0x505),stream_fields={})
        session.start();session.accept(link.reply(uint(65544)));session.accept(link.reply(unit()))
        session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')));session.accept(link.reply())
        self.assertEqual(link.commands[-1].encode(),stream_subscribe(5,0x508,fields=()).encode())
        session.accept(link.reply())
        self.assertEqual(link.commands[-1].encode(),stream_subscribe(6,0x505,fields=()).encode())
        session.accept(link.reply());session.accept(link.reply())
        self.assertEqual(session.state,SessionState.STREAMING)
        session.close()

    def test_explicit_clock_sampling_requires_stream_and_resets_on_close(self):
        class Transport:
            def __init__(self):self.calls=0
            def read_tracker_clock_ctrl1(self,deadline):self.calls+=1;return 9000
        link=Link();link.transport=Transport();session=EyeSession(link,response_profile='revision')
        with self.assertRaises(EyeSessionError):session.synchronize_ctrl1_clock(1)
        self.assertEqual(link.transport.calls,0)
        session.state=SessionState.STREAMING
        clock=iter((10000000,10100000))
        self.assertTrue(session.synchronize_ctrl1_clock(1,clock_ns=lambda:next(clock)))
        self.assertEqual(session.time_sync.offset,1050)
        session.close();self.assertIsNone(session.time_sync.offset)

    def test_timed_wearable_output_requires_an_offset(self):
        from test_readout import wearable_message
        from sranipal_linux.tobii_protocol import decode_service_message
        from sranipal_linux.tobii_link import UsbServiceMessage
        source=decode_service_message(wearable_message())
        payload=bytearray(source.payload)
        struct.pack_into('>I',payload,5,(23<<16)|0xbb8)
        def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
        def field(identity,value):return typed(5,struct.pack('>I',0x20bb9))+uint(identity)+value
        vec=typed(5,struct.pack('>I',0x31f42))+typed(3,struct.pack('>i',65536))*3
        for identity in (14,15,18,19,20,21,26,27):
            payload+=field(identity,vec if identity in (18,20) else uint(1))
        packet=UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x505,0,bytes(payload)))
        session=EyeSession(Link(),response_profile='revision');session.state=SessionState.STREAMING;session.subscribed=[0x505]
        with self.assertRaises(EyeSessionError):session.decode_timed_htc_sample(packet)
        session.time_sync.update(10000,10100,9000)
        sample=session.decode_timed_htc_sample(packet)
        self.assertEqual((sample.source_frame,sample.source_timestamp_div1000),(1,123457))
        self.assertEqual(sample.verbose.combined.eye.origin_mm.x,1.)

    def test_legacy_clock_sampling_is_explicit_and_propagates_errors(self):
        class Transport:
            def __init__(self):self.calls=0;self.fail=False
            def read_tracker_clock_legacy(self,deadline):
                self.calls+=1
                if self.fail:raise OSError('Transfer failed')
                return 9000
        link=Link();link.transport=Transport();session=EyeSession(link,response_profile='revision')
        with self.assertRaises(EyeSessionError):session.synchronize_legacy_clock(1)
        self.assertEqual(link.transport.calls,0)
        session.state=SessionState.STREAMING
        clock=iter((10000000,10100000,10200000))
        self.assertTrue(session.synchronize_legacy_clock(1,clock_ns=lambda:next(clock)))
        self.assertEqual(session.time_sync.offset,1050)
        link.transport.fail=True
        with self.assertRaises(OSError):session.synchronize_legacy_clock(1,clock_ns=lambda:next(clock))
        self.assertEqual(session.time_sync.offset,1050)

    def test_handshake_and_shutdown_follow_acknowledgments(self):
        link=Link();session=EyeSession(link,response_profile='revision');session.start()
        self.assertEqual(link.commands[-1].opcode,1000)
        session.accept(link.reply(uint(65544)))
        self.assertEqual(link.commands[-1].opcode,1420)
        session.accept(link.reply(unit()))
        self.assertEqual(link.commands[-1].opcode,1900)
        session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')))
        self.assertEqual(link.commands[-1].opcode,1911)
        session.accept(link.reply())
        self.assertEqual(link.commands[-1].opcode,1220)
        session.accept(link.reply());self.assertEqual(link.commands[-1].opcode,1220)
        session.accept(link.reply());self.assertEqual(link.commands[-1].opcode,1915)
        session.accept(link.reply());self.assertEqual(session.state,SessionState.STREAMING)
        session.stop();self.assertEqual(link.commands[-1].opcode,1230)
        session.accept(link.reply());self.assertEqual(link.commands[-1].opcode,1230)
        session.accept(link.reply());self.assertEqual(session.state,SessionState.CLOSED)
        self.assertTrue(link.closed)

    def test_rejection_and_invalid_version_close_session(self):
        for reply in (lambda link:link.reply(status=7),lambda link:link.reply(uint(1))):
            link=Link();session=EyeSession(link,response_profile='revision');session.start()
            with self.assertRaises((EyeSessionError,ValueError)):session.accept(reply(link))
            self.assertEqual(session.state,SessionState.FAILED);self.assertTrue(link.closed)

    def test_stale_reply_cannot_advance_state(self):
        link=Link();session=EyeSession(link,response_profile='revision');session.start()
        with self.assertRaises(EyeSessionError):session.accept(ServiceMessage(0x52,99,0,1000,0,uint(65544)))
        self.assertEqual(session.state,SessionState.NEGOTIATING)

    def test_real_link_correlates_fragmented_handshake_responses(self):
        class Transport:
            def __init__(self):self.reads=[];self.writes=[];self.closed=False
            def write(self,data,deadline):self.writes.append(data);return len(data)
            def read(self,deadline):return self.reads.pop(0)
            def close(self):self.closed=True
        transport=Transport()
        link=ServiceLink(transport,incoming_length_mode='total',outgoing_length_mode='excludes-prefix')
        session=EyeSession(link,response_profile='revision');session.start()
        def respond(opcode,identity,payload=b''):
            body=b'\0\0'+payload if payload else b''
            raw=struct.pack('>6I',0x52,identity,0,opcode,0,len(body))+body
            raw=wrap_service_message(raw,length_mode='total')
            transport.reads.extend((raw[:9],raw[9:]))
            session.poll(10);session.poll(10)
        respond(1000,1,uint(65544))
        respond(1420,2,unit())
        respond(1900,3,uint(1001)+uint(0)+blob(b'challenge'))
        respond(1911,4)
        respond(1220,5)
        respond(1220,6)
        respond(1915,7)
        self.assertEqual(session.state,SessionState.STREAMING)
        session.calibrate('start');respond(1010,8)
        self.assertEqual(session.calibration.state.value,'active')
        session.calibrate('collect',(0.,0.,1.));respond(1031,9)
        session.calibrate('stop');respond(1020,10)
        self.assertEqual(session.calibration.state.value,'idle')
        session.stop();respond(1230,11);respond(1230,12)
        self.assertTrue(transport.closed)

    def test_platform_negotiation_records_selected_version_before_next_request(self):
        for version in (*range(0x10000, 0x10009), 0xffff, 0x10009, 0xffffffff):
            link = Link()
            session = EyeSession(link, response_profile='platform-service')
            session.start()
            self.assertIsNone(session.protocol_version)
            session.accept(link.reply(uint(version)))
            self.assertEqual(session.protocol_version, version)
            self.assertEqual(link.commands[-1].opcode, 1600)
            session.close()

    def test_platform_property_query_and_version_floor_before_next_stage(self):
        for version in range(65536, 65545):
            link = Link()
            session = EyeSession(link, response_profile='platform-service')
            session.start()
            session.accept(link.reply(uint(version)))
            session.accept(link.reply(uint(0) + uint(0) + uint(0)))
            if version < 65540:
                with self.assertRaisesRegex(EyeSessionError, f'device selected {version}'):
                    session.accept(link.reply(unit()))
                self.assertEqual([cmd.opcode for cmd in link.commands], [1000, 1600, 1420])
                self.assertTrue(link.closed)
            else:
                session.accept(link.reply(unit()))
                self.assertEqual(link.commands[-1].opcode, 1330)
                session.accept(link.reply(tracker_property(value=b'')))
                self.assertEqual(session.tracker_properties, {'integration_type': ''})
                self.assertEqual(link.commands[-1].opcode, 1490)
                session.accept(link.reply(tracker_property(3, b'true') + tracker_property(8, b'false')))
                self.assertTrue(session.device_paused)
                self.assertFalse(session.device_calibration_active)
                self.assertIsNone(session.power_save_active)
                self.assertEqual(link.commands[-1].opcode, 1220)
            session.close()

    def test_missing_integration_type_or_rejected_metadata_stops_handshake(self):
        for payload, status in ((tracker_property(3), 0), (b'x', 0), (b'', 7)):
            link = Link()
            session = EyeSession(link, response_profile='platform-service')
            session.start()
            session.accept(link.reply(uint(65544)))
            session.accept(link.reply(uint(0) + uint(0) + uint(0)))
            session.accept(link.reply(unit()))
            with self.assertRaisesRegex((ValueError, EyeSessionError), 'opcode 1330'):
                session.accept(link.reply(payload, status))
            self.assertIsNone(session.tracker_properties)
            self.assertEqual(link.commands[-1].opcode, 1330)
            self.assertTrue(link.closed)

    def test_revision_profile_keeps_its_protocol_pin(self):
        link = Link()
        session = EyeSession(link, response_profile='revision')
        session.start()
        with self.assertRaisesRegex(ValueError, 'unsupported negotiated protocol 65543'):
            session.accept(link.reply(uint(65543)))
        self.assertIsNone(session.protocol_version)
        self.assertEqual(len(link.commands), 1)

    def test_platform_handshake_uses_wire_uint_and_reports_the_failed_opcode(self):
        tag_one = b'\x01' + struct.pack('>II', 4, 65544)
        for bad_version, bad_challenge in ((False, False), (True, False), (False, True)):
            with self.subTest(bad_version=bad_version, bad_challenge=bad_challenge):
                link = Link()
                session = EyeSession(link, response_profile='platform-service', streams=(0x50b,))
                session.start()
                if bad_version:
                    with self.assertRaisesRegex(ValueError, 'negotiating .*opcode 1000'):
                        session.accept(link.reply(tag_one))
                    self.assertTrue(link.closed)
                    continue
                session.accept(link.reply(uint(65544)))
                session.accept(link.reply(uint(0) + uint(0) + uint(0)))
                session.accept(link.reply(unit()))
                session.accept(link.reply(tracker_property()))
                session.accept(link.reply())
                if bad_challenge:
                    with self.assertRaisesRegex(ValueError, 'challenging .*opcode 1900'):
                        session.accept(link.reply(uint(1001) + tag_one + blob(b'challenge')))
                    self.assertTrue(link.closed)
                    continue
                session.accept(link.reply(uint(1001) + uint(0) + blob(b'challenge')))
                self.assertEqual(link.commands[-1].opcode, 1911)

    def test_rejection_of_second_stream_does_not_claim_streaming(self):
        link=Link();session=EyeSession(link,response_profile='revision');session.start()
        session.accept(link.reply(uint(65544)));session.accept(link.reply(unit()))
        session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')))
        session.accept(link.reply());session.accept(link.reply())
        self.assertEqual(session.subscribed,[0x50b])
        with self.assertRaises(EyeSessionError):session.accept(link.reply(status=3))
        self.assertEqual(session.state,SessionState.FAILED);self.assertTrue(link.closed)

    def test_only_explicit_optional_subscription_can_be_rejected(self):
        for streams,optional,error_payload in (((0x509,),False,b''),((0x505,0x509),True,b''),
                                                ((0x509,0x505),True,b'unexpected')):
            with self.subTest(streams=streams,optional=optional):
                link=Link()
                session=EyeSession(link,response_profile='revision',streams=streams,optional_foveated=optional)
                session.start()
                for payload in (uint(65544),unit(),uint(1001)+uint(0)+blob(b'challenge'),b''):
                    session.accept(link.reply(payload))
                with self.assertRaises(EyeSessionError):session.accept(link.reply(error_payload,status=17))
                self.assertTrue(link.closed)
                self.assertEqual(session.state,SessionState.FAILED)

    def test_wearable_event_reaches_measurement_decoder(self):
        from test_readout import wearable_message
        from sranipal_linux.tobii_protocol import decode_service_message
        from sranipal_linux.tobii_link import UsbServiceMessage
        link=Link();session=EyeSession(link,response_profile='revision');session.start()
        session.accept(link.reply(uint(65544)));session.accept(link.reply(unit()))
        session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')))
        for _ in range(4):session.accept(link.reply())
        sample=session.decode_event(UsbServiceMessage(0,decode_service_message(wearable_message())))
        self.assertEqual(sample.source_timestamp,123456789)
        self.assertEqual(sample.left.validity,31)

    def test_limited_image_stream_returns_source_fields_without_guessing_shape(self):
        from sranipal_linux.tobii_link import UsbServiceMessage
        from test_limited_image_event import event as image_event
        link=Link();session=EyeSession(link,response_profile='revision',streams=(0x508,0x505));session.start()
        session.accept(link.reply(uint(65544)));session.accept(link.reply(unit()))
        session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')))
        for _ in range(4):session.accept(link.reply())
        self.assertEqual(session.subscribed,[0x508,0x505])
        event=UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x508,0,image_event()))
        fields=session.decode_event(event)
        self.assertEqual(fields[-1].value,b'pixels')

    def test_limited_image_wire_events_reach_pairing_and_packed_model_input(self):
        from sranipal_linux.tobii_link import UsbServiceMessage
        def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
        def image_event(eye):
            region=(uint(0x20100).replace(b'\x02',b'\x05',1)+uint(0)+
                    uint(0x932c8).replace(b'\x02',b'\x05',1)+uint(eye)+
                    typed(3,struct.pack('>i',0))*2+uint(0)*2+uint(200)*3+uint(0))
            blob_data=bytes([eye+3])*40000
            fields=((1,typed(6,struct.pack('>Q',123))),(2,uint(8)),(4,uint(100)),
                    (8,region),(15,blob(blob_data)))
            descriptor=lambda n:typed(5,struct.pack('>I',n))
            payload=descriptor((len(fields)<<16)|0xbb8)+b''.join(descriptor(0x20bb9)+uint(k)+v for k,v in fields)
            return UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x508,0,payload))
        link=Link();session=EyeSession(link,response_profile='revision',streams=(0x508,0x505));session.start()
        session.accept(link.reply(uint(65544)));session.accept(link.reply(unit()))
        session.accept(link.reply(uint(1001)+uint(0)+blob(b'challenge')))
        for _ in range(4):session.accept(link.reply())
        self.assertIsNone(session.decode_limited_pair(image_event(0)))
        pair=session.decode_limited_pair(image_event(1))
        self.assertTrue(pair.same_frame)
        self.assertEqual((pair.packed()[0,0],pair.packed()[0,100]),(3,4))

    def test_calibration_timeout_keeps_device_state_uncertain(self):
        class Transport:
            def write(self,data,deadline):return len(data)
            def read(self,deadline):return None
            def close(self):pass
        now=[0.0]
        link=ServiceLink(Transport(),incoming_length_mode='total',outgoing_length_mode='total',
                         clock=lambda:now[0],timeout=5)
        session=EyeSession(link,response_profile='revision')
        session.state=SessionState.STREAMING
        session.subscribed=[0x505]
        session.calibrate('start')
        with self.assertRaises(EyeSessionError):session.stop()
        now[0]=5.0
        session.poll(6.0)
        self.assertEqual(session.calibration.state.value,'uncertain')
        self.assertEqual(session.state,SessionState.STREAMING)
        with self.assertRaises(CalibrationError):session.calibrate('start')

    def test_only_matching_calibration_timeout_retires_the_command(self):
        from sranipal_linux.calibration import CalibrationState
        class PollLink(Link):
            def poll(self, deadline):
                return self.batch
        link = PollLink()
        session = EyeSession(link, response_profile='revision')
        session.state = SessionState.STREAMING
        request = session.calibrate('start')
        other = SimpleNamespace(message_id=request.message_id, opcode=1490)
        for expired, expected in ((other, CalibrationState.WAITING), (request, CalibrationState.UNCERTAIN)):
            link.batch = SimpleNamespace(responses=(), events=(), expired_requests=(expired,))
            session.poll(1)
            self.assertEqual(session.calibration.state, expected)
            self.assertEqual(session.state, SessionState.STREAMING)
        self.assertEqual(link.commands, [request])
