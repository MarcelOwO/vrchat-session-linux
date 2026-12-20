import struct
import unittest
from unittest.mock import patch
from sranipal_linux.tobii_link import ServiceLink,UsbServiceFramer,PlatformUsbFramer,wrap_service_message,platform_usb_writes
from sranipal_linux.tobii_commands import calibration_start,calibration_apply,stream_subscribe,stream_unsubscribe
from sranipal_linux.tobii_protocol import ServiceProtocolError

def message(kind,identity,opcode,status=0,body=b''):
    payload=b'\0\0'+body if body else b''
    return struct.pack('>6I',kind,identity,0,opcode,status,len(payload))+payload

class FakeUsb:
    def __init__(self):self.reads=[];self.writes=[];self.closed=False;self.fail=False;self.channel_calls=[]
    def open_channel(self,channel,deadline):self.channel_calls.append(('open',channel))
    def close_channel(self,channel,deadline):self.channel_calls.append(('close',channel))
    def read(self,deadline):return self.reads.pop(0) if self.reads else None
    def write(self,data,deadline):
        self.writes.append(data)
        if self.fail:raise OSError('mock transport failure')
        return len(data)
    def close(self):self.closed=True

class LinkTests(unittest.TestCase):
    def test_response_expiring_between_scan_and_accept_is_reported(self):
        usb=FakeUsb();link=ServiceLink(usb,incoming_length_mode='total',outgoing_length_mode='total',clock=lambda:0.,timeout=1.)
        command=link.request(calibration_start)
        usb.reads=[wrap_service_message(message(0x52,command.message_id,command.opcode),length_mode='total')]
        with patch.object(link.broker,'clock',side_effect=[.9,1.]):batch=link.poll(2.)
        self.assertEqual(batch.responses,())
        self.assertEqual([(x.message_id,x.opcode) for x in batch.expired_requests],[(command.message_id,command.opcode)])
        self.assertEqual(len(batch.rejected_responses),1)
        self.assertEqual(link.broker.pending_count,0);self.assertFalse(link.closed)
        link.close()

    def test_coalesced_images_only_reach_tracking_after_subscription_ack(self):
        from sranipal_linux.eye_session import EyeSession, SessionState
        for chunk_size in (1, 16, 4096):
            with self.subTest(chunk_size=chunk_size):
                usb = FakeUsb()
                link = ServiceLink(usb, platform_channel=2)
                link.open_platform_channel(2.)
                session = EyeSession(link, response_profile='platform-service', streams=(0x50b,))
                try:
                    # Isolate delivery across the subscription acknowledgment;
                    # the access exchange has completed before this boundary.
                    session._image_access_open = True
                    session._subscribe_current()
                    identity, opcode = session.pending
                    body = b''.join((message(0x53, 0, 0x50b, body=b'before'),
                                     message(0x52, identity, opcode),
                                     message(0x53, 0, 0x50b, body=b'after')))
                    wire = struct.pack('<II', 1 << 2, len(body) + 8) + body
                    usb.reads.extend(wire[i:i+chunk_size] for i in range(0,len(wire),chunk_size))
                    accepted = []
                    while usb.reads:
                        accepted.extend(session.poll(2.))
                    self.assertEqual([p.message.payload for p in accepted], [b'after'])
                    self.assertEqual([p.message.payload for p in session.drain_auxiliary_events()], [b'before'])
                    self.assertEqual(session.state, SessionState.LOCKING)
                finally:
                    session.close()

    def test_native_notification_and_stream_ids_do_not_complete_pending_query(self):
        from sranipal_linux.eye_session import EyeSession, SessionState
        usb = FakeUsb()
        link = ServiceLink(usb, platform_channel=0)
        link.open_platform_channel(link.clock()+1)
        session = EyeSession(link, response_profile='platform-service', streams=(0x505,))
        self.addCleanup(session.close)
        session.state = SessionState.STREAMING
        session.subscribed = [0x505]
        pending = session.query_device_property('enabled_eye')
        identity = pending.message_id
        def uint(value):
            return struct.pack('>BII', 2, 4, value)
        def batch(*frames):
            raw = b''.join(frames)
            usb.reads.append(struct.pack('<II', 1, len(raw)+8) + raw)
            return session.poll(link.clock()+1)
        events = batch(message(0x4e, identity, 3220, body=uint(33)),
                       message(0x4e, identity, 3220, body=b'invalid'),
                       message(0x4e, identity, 3110, body=uint(1)),
                       message(0x4e, identity, 0x505, body=b'wrong class'),
                       message(0x53, identity, 3220, body=uint(44)),
                       message(0x53, identity, 0x505, body=b'gaze'))
        self.assertEqual([p.message.payload for p in events], [b'gaze'])
        self.assertEqual(session.device_calibration_profile_id, 33)
        self.assertEqual(session.calibration_profile_generation, 1)
        self.assertTrue(session.device_paused)
        self.assertEqual(session.rejected_tracker_notifications, 1)
        self.assertEqual(link.broker.pending_count, 1)
        self.assertEqual(batch(message(0x52,identity,3170,body=uint(2))), ())
        self.assertEqual(session.device_properties['enabled_eye'],2)
        self.assertEqual(link.broker.pending_count,0)

    def test_final_unsubscribe_retires_observations_and_trailing_events(self):
        from sranipal_linux.eye_session import EyeSession, SessionState
        usb = FakeUsb()
        link = ServiceLink(usb, incoming_length_mode='total', outgoing_length_mode='total')
        session = EyeSession(link, response_profile='revision')
        session.state = SessionState.STREAMING
        session.subscribed = [0x505, 0x508]
        session.device_calibration_profile_id = 19
        session.device_properties['enabled_eye'] = 2
        session.power_save_active = False
        session.stop()
        identity, opcode = session.pending
        def enqueue(*packets):
            usb.reads.append(b''.join(wrap_service_message(p, length_mode='total') for p in packets))
        enqueue(message(0x53, 0, 3220, body=b'bad'), message(0x52, identity, opcode))
        self.assertEqual(session.poll(2.), ())
        self.assertEqual(session.state, SessionState.STOPPING)
        self.assertEqual(session.subscribed, [0x505])
        self.assertFalse(usb.closed)
        identity, opcode = session.pending
        enqueue(message(0x52, identity, opcode),
                   message(0x53, 0, 3220, body=b'bad'),
                   message(0x53, 0, 0x505, body=b'late'))
        self.assertEqual(session.poll(2.), ())
        self.assertEqual(session.state, SessionState.CLOSED)
        self.assertIsNone(session.device_calibration_profile_id)
        self.assertIsNone(session.power_save_active)
        self.assertEqual(session.device_properties, {})
        self.assertEqual(session.drain_auxiliary_events(), ())
        generation = session.calibration.generation
        session.close()
        self.assertEqual(session.calibration.generation, generation)
        self.assertEqual(len(usb.writes), 2)
        self.assertTrue(usb.closed)

    def test_late_calibration_reply_marks_uncertain_without_killing_stream(self):
        from sranipal_linux.eye_session import EyeSession,SessionState
        from sranipal_linux.calibration import CalibrationState
        usb=FakeUsb();now=[0.]
        link=ServiceLink(usb,incoming_length_mode='total',outgoing_length_mode='total',clock=lambda:now[0],timeout=1.)
        session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        command=session.calibrate('start')
        usb.reads=[wrap_service_message(message(0x52,command.message_id,command.opcode),length_mode='total')]
        # Broker accepts before its deadline, but calibration's separate clock
        # reaches its deadline before the reply is applied.
        session.calibration.clock=lambda:1.
        with patch.object(link.broker,'clock',return_value=.9):self.assertEqual(session.poll(2.),())
        self.assertEqual(session.state,SessionState.STREAMING)
        self.assertEqual(session.calibration.state,CalibrationState.UNCERTAIN)
        self.assertIsNone(session.calibration.pending);self.assertFalse(link.closed)
        session.close()

    def test_handshake_reply_expiry_between_scan_and_accept_fails_session(self):
        from sranipal_linux.eye_session import EyeSession,EyeSessionError,SessionState
        usb=FakeUsb();link=ServiceLink(usb,incoming_length_mode='total',outgoing_length_mode='total',clock=lambda:0.,timeout=1.)
        session=EyeSession(link,response_profile='revision');session.start()
        identity,opcode=session.pending
        usb.reads=[wrap_service_message(message(0x52,identity,opcode),length_mode='total')]
        with patch.object(link.broker,'clock',side_effect=[.9,1.]):
            with self.assertRaisesRegex(EyeSessionError,'timed out'):session.poll(2.)
        self.assertEqual(session.state,SessionState.FAILED);self.assertTrue(link.closed)

    def test_calibration_reply_expiry_between_scan_and_accept_marks_uncertain(self):
        from sranipal_linux.eye_session import EyeSession,SessionState
        from sranipal_linux.calibration import CalibrationState
        usb=FakeUsb();link=ServiceLink(usb,incoming_length_mode='total',outgoing_length_mode='total',clock=lambda:0.,timeout=1.)
        session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        command=session.calibrate('start')
        usb.reads=[wrap_service_message(message(0x52,command.message_id,command.opcode),length_mode='total')]
        with patch.object(link.broker,'clock',side_effect=[.9,1.]):self.assertEqual(session.poll(2.),())
        self.assertEqual(session.state,SessionState.STREAMING)
        self.assertEqual(session.calibration.state,CalibrationState.UNCERTAIN)
        self.assertFalse(link.closed);session.close()
    def test_platform_input_reassembles_inner_messages_across_envelopes_and_usb_reads(self):
        raw=message(0x53,0,0x505,body=b'wearable')
        def envelope(mask,data):return struct.pack('<II',mask,len(data)+8)+data
        stream=(envelope(1,raw[:3])+envelope(2,b'not our channel')+
                envelope(1,raw[3:20])+envelope(3,raw[20:]))
        framer=PlatformUsbFramer(channel=0);packets=[]
        for byte in stream:packets.extend(framer.feed(bytes([byte])))
        framer.finish();self.assertEqual(len(packets),1)
        self.assertEqual((packets[0].direction,packets[0].message.payload),(3,b'wearable'))
        with self.assertRaises(ServiceProtocolError):framer.feed(struct.pack('<II',1,8))

    def test_platform_dispatches_complete_gaze_before_end_of_image_envelope(self):
        gaze = message(0x53, 0, 0x505, body=b'gaze')
        image = message(0x53, 0, 0x508, body=b'image' * 4000)
        usb = FakeUsb()
        link = ServiceLink(usb, platform_channel=0)
        link.open_platform_channel(1)
        wire = struct.pack('<II', 3, 8+len(gaze)+len(image)) + gaze + image
        usb.reads = [wire[:16384], None, wire[16384:]]
        self.assertEqual([p.message.payload for p in link.poll(1).events], [b'gaze'])
        self.assertFalse(link.poll(1).events)
        completed = link.poll(1).events
        self.assertEqual([(p.direction, p.message.payload) for p in completed], [(3,b'image'*4000)])
        link.close()

    def test_platform_reports_truncated_envelope_after_dispatch_and_reset_clears_partial_state(self):
        raw = message(0x53, 0, 0x505, body=b'gaze')
        header = struct.pack('<II', 1, 8+2*len(raw))
        framer = PlatformUsbFramer(channel=0)
        self.assertEqual(len(framer.feed(header + raw + raw[:7])), 1)
        with self.assertRaisesRegex(ServiceProtocolError, 'Truncated USB envelope'):
            framer.finish()
        framer.reset()
        self.assertEqual(len(framer.feed(header + raw*2)), 2)
        framer.finish()

    def test_platform_outgoing_chunks_and_correlated_fragmented_response(self):
        usb=FakeUsb();link=ServiceLink(usb,platform_channel=0)
        with self.assertRaises(RuntimeError):link.request(calibration_start)
        link.open_platform_channel(1)
        command=link.request(lambda identity:calibration_apply(identity,bytes(12000)))
        with self.assertRaises(RuntimeError):link.close_platform_channel(1)
        self.assertGreater(len(usb.writes),1)
        inner=b''
        for chunk in usb.writes:
            channel,count=struct.unpack_from('<II',chunk)
            self.assertEqual(channel,0);self.assertEqual(count,len(chunk)-8)
            self.assertNotEqual(count%512,0);self.assertLessEqual(count,4087)
            inner+=chunk[8:]
        self.assertEqual(inner,command.encode())
        response=message(0x52,command.message_id,command.opcode)
        usb.reads=[struct.pack('<II',1,8+len(part))+part for part in (response[:10],response[10:])]
        self.assertEqual(link.poll(1).responses,())
        self.assertEqual(len(link.poll(1).responses),1)
        link.close_platform_channel(1)
        self.assertEqual(usb.channel_calls,[('open',0),('close',0)])
        link.close()

    def test_platform_channel_requires_explicit_valid_configuration(self):
        for channel in (-1,12,True):
            with self.assertRaises(ValueError):PlatformUsbFramer(channel=channel)
        with self.assertRaises(ValueError):ServiceLink(FakeUsb(),platform_channel=0,incoming_length_mode='total')
        with self.assertRaises(ValueError):platform_usb_writes(calibration_start(1).encode(),channel=12)
    def test_explicit_outer_modes_and_fragmented_error_response(self):
        for mode in ('total','excludes-prefix'):
            raw=wrap_service_message(message(0x52,1,1010,9),length_mode=mode,direction=7)
            for width in (1,7,8,31,32):
                framer=UsbServiceFramer(length_mode=mode);packets=[]
                for offset in range(0,len(raw),width):packets+=framer.feed(raw[offset:offset+width])
                framer.finish()
                self.assertEqual(packets[0].direction,7)
                self.assertEqual(packets[0].message.status,9)

    def test_link_separates_correlated_replies_stream_events_and_stale_data(self):
        usb=FakeUsb()
        with ServiceLink(usb,incoming_length_mode='total',outgoing_length_mode='excludes-prefix') as link:
            command=link.request(calibration_start)
            usb.reads=[b''.join(wrap_service_message(raw,length_mode='total') for raw in (
                message(0x53,0,0x505,body=b'wearable'),
                message(0x52,command.message_id,command.opcode,4),
                message(0x52,command.message_id,command.opcode,4)))]
            batch=link.poll(1)
            self.assertEqual(len(batch.responses),1)
            self.assertEqual(batch.responses[0][1].status,4)
            self.assertEqual(len(batch.events),1)
            self.assertEqual(len(batch.rejected_responses),1)
        self.assertTrue(usb.closed)
        with self.assertRaises(RuntimeError):link.poll(1)

    def test_write_error_and_malformed_read_close_without_retry(self):
        usb=FakeUsb();usb.fail=True
        link=ServiceLink(usb,incoming_length_mode='total',outgoing_length_mode='total')
        with self.assertRaises(OSError):link.request(calibration_start)
        self.assertTrue(usb.closed);self.assertEqual(len(usb.writes),1)
        usb=FakeUsb();usb.reads=[struct.pack('<II',0,0xffffffff)]
        link=ServiceLink(usb,incoming_length_mode='total',outgoing_length_mode='total')
        with self.assertRaises(ServiceProtocolError):link.poll(1)
        self.assertTrue(usb.closed)

    def test_zero_length_usb_packet_does_not_close_link(self):
        usb=FakeUsb();usb.reads=[b'']
        link=ServiceLink(usb,incoming_length_mode='total',outgoing_length_mode='total')
        self.assertEqual(link.poll(1).events,())
        self.assertFalse(usb.closed)
        link.close()

    def test_subscription_commands_select_only_implemented_streams(self):
        for stream in (0x505,0x508,0x50b):
            subscribe=stream_subscribe(1,stream,fields=(1,2,3))
            self.assertEqual(subscribe.opcode,1220)
            self.assertEqual(stream_unsubscribe(2,stream).opcode,1230)
        for fields in ((1,1),(-1,),(True,),(2**32,)):
            with self.assertRaises(ValueError):stream_subscribe(1,0x505,fields=fields)
        with self.assertRaises(ValueError):stream_subscribe(1,999)
