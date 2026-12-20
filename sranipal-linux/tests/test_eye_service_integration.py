"""Synthetic USB-through-SDK integration; no device operations."""
from contextlib import ExitStack
import ctypes as C
import os
import struct
import tempfile
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch
from types import SimpleNamespace
from sranipal_linux.eye_service import EyeService,EyeServiceState
from sranipal_linux.eye_session import EyeSession,EYE_RUNTIME_FIELDS,PLATFORM_HTC_EYE_STREAMS,SessionState,EyeSessionError
from sranipal_linux.calibration_workflow import WorkflowState
from sranipal_linux.frames import EyeData, EyeDataV2
from sranipal_linux.tobii_link import ServiceLink
from sranipal_linux.tobii_protocol import decode_service_message
from test_readout import wearable_message
from test_eye_session import uint,blob,unit,tracker_property

def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
def desc(n):return typed(5,struct.pack('>I',n))
def event_image(eye):
    region=desc(0x20100)+uint(0)+desc(0x932c8)+uint(eye)+typed(3,struct.pack('>i',0))*2+uint(0)*2+uint(200)*3+uint(0)
    data=bytes([eye+1])*40000;image_blob=typed(0x15,struct.pack('>I',len(data))+data)
    fields=((1,typed(6,struct.pack('>Q',123+eye))),(2,uint(8)),(4,uint(100)),(8,region),(15,image_blob))
    return desc((len(fields)<<16)|0xbb8)+b''.join(desc(0x20bb9)+uint(k)+v for k,v in fields)
def event_wearable(frame_sequence=100):
    payload=bytearray(decode_service_message(wearable_message()).payload)
    struct.pack_into('>I',payload,5,(25<<16)|0xbb8)
    vector=desc(0x31f42)+typed(3,struct.pack('>i',65536))*3
    for field in (14,15,18,19,20,21,26,27):
        payload+=desc(0x20bb9)+uint(field)+(vector if field in (18,20) else uint(frame_sequence if field==15 else 1))
    payload+=desc(0x20bb9)+uint(28)+uint(1)
    payload+=desc(0x20bb9)+uint(29)+typed(3,struct.pack('>i',819200))
    return bytes(payload)
def inner(kind,identity,opcode,payload=b'',status=0):
    body=b'\0\0'+payload if payload else b''
    return struct.pack('>6I',kind,identity,0,opcode,status,len(body))+body
def envelope(payload):return struct.pack('<II',1,len(payload)+8)+payload

class FakeTransport:
    def __init__(self):self.reads=[];self.writes=[];self.calls=[];self.closed=False
    def open_channel(self,channel,deadline):self.calls.append(('open',channel))
    def close_channel(self,channel,deadline):self.calls.append(('close',channel))
    def read_tracker_clock_ctrl1(self,deadline):self.calls.append(('clock',));return 9000000
    def write(self,data,deadline):self.writes.append(data);return len(data)
    def read(self,deadline):return self.reads.pop(0) if self.reads else None
    def close(self):self.closed=True

class IntegrationTests(unittest.TestCase):
    def test_wearable_only_handshake_publishes_device_openness_and_tears_down_gaze(self):
        for fallback in (False,True):
            with self.subTest(fallback=fallback):
                self._check_wearable_acquisition(fallback)

    def _check_wearable_acquisition(self, fallback):
        import io
        from sranipal_linux.live_readout import read_live_frame
        from sranipal_linux.tobii_wearable import decode_wearable_payload
        from sranipal_linux.eye_measurements import verbose_from_wearable
        from sranipal_linux.timed_eye_capture import write_header
        from sranipal_linux.readout import iter_readout

        transport = FakeTransport()
        clock = lambda:10.
        link = ServiceLink(transport, platform_channel=0, clock=clock)
        link.open_platform_channel(20)
        association = 'htc-buffer' if fallback else 'wearable-only'
        session = EyeSession(link, response_profile='platform-service', streams=PLATFORM_HTC_EYE_STREAMS if fallback else (0x505,),
                             allow_partial_measurements=True,allow_wearable_fallback=fallback)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory), patch(
                'sranipal_linux.eye_runtime.EyePipeline', side_effect=AssertionError('image model loaded')):
            service = EyeService(session, clock_method='ctrl1', association=association, sync_interval=5,
                                 pipeline=object() if fallback else None, publish_eye_image=fallback,
                                 clock=clock, clock_ns=lambda:10_000_000_000)
            if fallback:
                service.runtime.configure_tracking_status(lambda _:self.fail('Image prediction ran after denial'))
            self.addCleanup(service.close)
            recording = io.BytesIO()
            write_header(recording, association, allow_partial=True)
            service.event_capture = recording
            service.record_clock_offsets = True
            service.start()
            def respond(opcode, body=b'', status=0, stream=0x505):
                request = decode_service_message(transport.writes[-1][8:])
                self.assertEqual(request.opcode, opcode)
                if opcode in (1220,1230):
                    self.assertEqual(request.payload[:9], uint(stream))
                transport.reads.append(envelope(inner(0x52,request.message_id,opcode,body,status=status)))
                service.step(20)
            respond(1000,uint(65544)); respond(1600,uint(0)+uint(0)+uint(0))
            respond(1420,unit()); respond(1330,tracker_property()); respond(1490)
            respond(1220)
            if fallback:
                respond(1900,uint(1001)+uint(0)+blob(b'test')); respond(1911)
                respond(1220,status=0x20000505,stream=0x50b)
                self.assertEqual(session.image_subscription_error,0x20000505)
                self.assertEqual(session.subscribed,[0x505])
                respond(1915)
            body = event_wearable(37)
            expected = verbose_from_wearable(decode_wearable_payload(body), allow_partial=True)
            transport.reads.append(envelope(inner(0x53,0,0x505,body)))
            frame, = service.step(20)
            live = read_live_frame('eye', directory=directory, include_auxiliary=True)
            self.assertEqual((live.data.frame_sequence, bytes(live.data.verbose)), (37, expected.verbose_bytes))
            self.assertEqual(bytes(frame), bytes(live.data))
            self.assertEqual(live.auxiliary, expected.verbose_bytes)
            self.assertEqual(service.runtime.last_publication['images'], [])
            self.assertEqual(sum(service.runtime.image_publications.values()), 0)
            self.assertEqual(service.streaming_image_events, 0)
            service.stop(); respond(1230)
            self.assertEqual(session.state, SessionState.CLOSED)
            self.assertIn(('close',0),transport.calls)
            recording.seek(0)
            row, = iter_readout(recording, format='timed-eye')
            self.assertEqual(row['eye_source'],'wearable-only')
            self.assertEqual(row['frame_sequence'], 37)
            self.assertEqual(row['images'], [])
            self.assertEqual(row['left']['openness'], expected.verbose.left.openness)

    def setUp(self):
        hid_mode = patch.dict(os.environ, SRANIPAL_LINUX_HID_NODE="frame")
        hid_mode.start()
        self.addCleanup(hid_mode.stop)

    def test_native_getter_receives_first_gaze_while_following_image_is_in_flight(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        native = C.CDLL(library)
        native.Initial.argtypes = [C.c_int32, C.c_void_p]
        native.GetEyeData_v2.argtypes = [C.POINTER(EyeDataV2)]
        transport = FakeTransport()
        link = ServiceLink(transport, platform_channel=0, clock=lambda:10.)
        link.open_platform_channel(20.)
        session = EyeSession(link, response_profile='platform-service', streams=PLATFORM_HTC_EYE_STREAMS)
        session.state = SessionState.STREAMING
        session.subscribed = list(PLATFORM_HTC_EYE_STREAMS)
        wire = envelope(inner(0x53,0,0x505,event_wearable(100)) + inner(0x53,0,0x50b,event_image(0)))
        right_and_gaze = envelope(inner(0x53,0,0x50b,event_image(1)) + inner(0x53,0,0x505,event_wearable(101)))
        transport.reads = [wire[:16384], None, wire[16384:], right_and_gaze]
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            with EyeService(session, clock_method='ctrl1', sync_interval=2, clock=lambda:10.,
                            clock_ns=lambda:10_000_000_000) as service, ExitStack() as cleanup:
                service.state = EyeServiceState.STREAMING
                service.runtime.activate_output()
                first, = service.step(20.)
                self.assertEqual(first.frame_sequence, 100)
                self.assertEqual(service.runtime.image_updates_by_eye, [0, 0])
                self.assertEqual(native.Initial(2, None), 0)
                cleanup.callback(native.Release, 2)
                received = EyeDataV2()
                self.assertEqual(native.GetEyeData_v2(C.byref(received)), 0)
                self.assertEqual(bytes(received), bytes(first))
                self.assertEqual(service.step(20.), ())
                self.assertEqual(service.step(20.), ())
                second, = service.step(20.)
                self.assertEqual((second.frame_sequence, service.runtime.image_updates_by_eye), (101, [1, 1]))
                self.assertEqual(native.GetEyeData_v2(C.byref(received)), 0)
                self.assertEqual(bytes(received), bytes(second))

    def test_stereo_images_straddling_first_clock_sample_reach_sdk(self):
        for association in ('latest-image','matching-frame-id'):
            with self.subTest(association=association):
                transport = FakeTransport()
                now = [10.]
                link = ServiceLink(transport,platform_channel=0,clock=lambda:now[0])
                link.open_platform_channel(30)
                session = EyeSession(link,response_profile='platform-service',streams=(0x505,0x50b))
                session.state = SessionState.STREAMING
                session.subscribed = [0x505,0x50b]
                with EyeService(session,clock_method='ctrl1',sync_interval=2,association=association,
                                clock=lambda:now[0],clock_ns=lambda:int(now[0]*1e9),
                                publisher=lambda _:None) as service:
                    service.state = EyeServiceState.STREAMING
                    service.next_sync = 12.
                    transport.reads.append(envelope(inner(0x53,0,0x50b,event_image(0)) +
                                                    inner(0x53,0,0x505,event_wearable(99))))
                    self.assertEqual(service.step(30),())
                    now[0] = 12.
                    transport.reads.append(envelope(inner(0x53,0,0x50b,event_image(1)) +
                                                    inner(0x53,0,0x505,event_wearable(100))))
                    frame, = service.step(30)
                    self.assertEqual(frame.frame_sequence,100)
                    self.assertEqual([image['source_timestamp'] for image in service.runtime.last_publication['images']],
                                     [123,124])
                    self.assertEqual((service.streaming_image_events,service.streaming_wearable_events,
                                      service.unsynchronized_measurements), (2,2,1))

    def test_feature_lock_boundary_is_independent_of_usb_read_grouping(self):
        from io import BytesIO
        from sranipal_linux.readout import iter_readout, sdk_eye_values
        from sranipal_linux.tobii_commands import feature_lock
        for association in ('htc-buffer','latest-image','matching-frame-id'):
            for merged in (False, True):
                with self.subTest(association=association, merged=merged):
                    transport = FakeTransport()
                    link = ServiceLink(transport, platform_channel=0, clock=lambda:10.)
                    link.open_platform_channel(20)
                    session = EyeSession(link, response_profile='platform-service', streams=(0x505,0x50b))
                    session.subscribed = [0x505,0x50b]
                    session._stream_index = 1
                    session._image_access_open = True
                    session._send(feature_lock, SessionState.LOCKING)
                    published = []
                    service = EyeService(session, clock_method='ctrl1', association=association, sync_interval=5,
                                         clock=lambda:10., clock_ns=lambda:10000000000,
                                         publisher=published.append)
                    service.event_capture = BytesIO()
                    service.state = EyeServiceState.STARTING
                    identity, opcode = session.pending
                    images = [event_image(i) for i in (0,1)]
                    live = event_wearable(101)
                    messages = (inner(0x53,0,0x50b,images[0]), inner(0x53,0,0x50b,images[1]),
                                inner(0x53,0,0x505,event_wearable(100)),
                                inner(0x52,identity,opcode), inner(0x53,0,0x505,live))
                    transport.reads = ([envelope(b''.join(messages))] if merged else list(map(envelope,messages)))
                    try:
                        with patch.object(service.runtime, '_consume_callback', wraps=service.runtime._consume_callback) as consume:
                            while transport.reads:
                                service.step(20)
                        expected = images if association == 'htc-buffer' else []
                        self.assertEqual([call.args[0].message.payload for call in consume.call_args_list], expected + [live])
                        self.assertEqual([frame.frame_sequence for frame in published],
                                         [101] if association == 'htc-buffer' else [])
                        self.assertEqual(service.event_capture.getvalue(), b''.join(
                            inner(0x53,0,0x50b,payload) for payload in expected) + inner(0x53,0,0x505,live))
                        if association == 'htc-buffer':
                            service.event_capture.seek(0)
                            row, = iter_readout(service.event_capture, format='service',
                                                sdk_clock_offset_us=session.time_sync.offset)
                            self.assertEqual({k:row[k] for k in sdk_eye_values(published[0])},
                                             sdk_eye_values(published[0]))
                    finally:
                        service.close()

    def test_timed_recording_replays_clock_changes_through_sdk_output(self):
        from io import BytesIO
        from sranipal_linux.readout import iter_readout, sdk_eye_values
        from sranipal_linux.timed_eye_capture import MAGIC
        transport = FakeTransport()
        link = ServiceLink(transport, platform_channel=0, clock=lambda:10.)
        link.open_platform_channel(20.)
        session = EyeSession(link,response_profile='platform-service')
        session.state = SessionState.STREAMING
        session.subscribed = [0x505,0x50b]
        published = []
        service = EyeService(session,clock_method='ctrl1',sync_interval=5,clock=lambda:10.,
                             publisher=published.append)
        self.addCleanup(service.close)
        service.state = EyeServiceState.STREAMING
        service.next_sync = 20.
        record = BytesIO()
        record.write(MAGIC)
        service.record_clock_offsets = True
        service.event_capture = record
        transport.reads.append(envelope(inner(0x53,0,0x50b,event_image(0))+inner(0x53,0,0x50b,event_image(1))))
        service.step(20.)
        offsets = [-2500, 3500]
        for sequence, offset in enumerate(offsets, start=1):
            session.time_sync.offset = offset
            transport.reads.append(envelope(inner(0x53,0,0x505,event_wearable(sequence))))
            service.step(20.)
        rows = list(iter_readout(BytesIO(record.getvalue()),format='timed-eye'))
        self.assertEqual([r['clock_offset_us'] for r in rows], offsets)
        self.assertEqual(published[1].timestamp - published[0].timestamp, 6)
        for row, frame in zip(rows, published):
            expected = sdk_eye_values(frame)
            self.assertEqual({key:row[key] for key in expected},expected)
        with self.assertRaisesRegex(ValueError, 'Truncated'):
            list(iter_readout(BytesIO(record.getvalue()[:-1]),format='timed-eye'))

    def test_platform_default_fields_preserve_partial_gaze_from_lock_through_replay(self):
        from io import BytesIO
        from sranipal_linux.readout import iter_readout, sdk_eye_values
        from sranipal_linux.timed_eye_capture import write_header
        from sranipal_linux.tobii_commands import stream_subscribe

        transport = FakeTransport()
        link = ServiceLink(transport,platform_channel=0,clock=lambda:10.)
        link.open_platform_channel(20.)
        session = EyeSession(link,response_profile='platform-service',streams=PLATFORM_HTC_EYE_STREAMS,
                             allow_partial_measurements=True)
        record = BytesIO()
        published = []
        with EyeService(session,clock_method='ctrl1',sync_interval=2,publisher=published.append,
                        clock=lambda:10.,clock_ns=lambda:10_000_000_000) as service:
            write_header(record,service.runtime.association,allow_partial=True)
            service.event_capture = record
            service.record_clock_offsets = True
            service.state = EyeServiceState.STARTING
            session._subscribe_current()
            for stream in PLATFORM_HTC_EYE_STREAMS:
                if stream == 0x50b:
                    for response in (uint(1001)+uint(0)+blob(b'challenge'), b''):
                        identity, opcode = session.pending
                        transport.reads.append(envelope(inner(0x52,identity,opcode,response)))
                        self.assertEqual(service.step(20.), ())
                identity, opcode = session.pending
                self.assertEqual(transport.writes[-1][8:], stream_subscribe(identity,stream,fields=()).encode())
                transport.reads.append(envelope(inner(0x52,identity,opcode)))
                self.assertEqual(service.step(20.), ())
            vector = desc(0x31f42) + typed(3,struct.pack('>i',65536))*3
            fields = ((1,typed(6,struct.pack('>Q',12345))), (15,uint(7)),
                      (4,vector), (5,uint(1)))
            body = desc((len(fields)<<16)|0xbb8) + b''.join(desc(0x20bb9)+uint(k)+v for k,v in fields)
            identity, opcode = session.pending
            gaze = inner(0x53,identity,0x505,body)
            transport.reads.append(envelope(gaze + inner(0x52,identity,opcode) + gaze))
            frame, = service.step(20.)
            self.assertEqual(published,[frame])
            self.assertEqual(frame.verbose.left.validity,2)
            self.assertEqual(frame.verbose.right.validity,0)
            self.assertEqual(frame.verbose.left.direction.x,1.)
            self.assertEqual(session.last_decoded_wearable_field_ids,[1,4,5,15])
            row, = iter_readout(BytesIO(record.getvalue()),format='timed-eye')
            expected = sdk_eye_values(frame)
            self.assertEqual({k:row[k] for k in expected},expected)
            missing_frame = desc(0x10bb8) + desc(0x20bb9) + uint(1) + fields[0][1]
            transport.reads.append(envelope(inner(0x53,0,0x505,missing_frame)))
            self.assertEqual(service.step(20.),())
            self.assertEqual(session.last_decoded_wearable_field_ids,[1])
            self.assertIn('missing [15]',service.runtime.last_wearable_decode_error)
            self.assertEqual(len(published),1)

    def test_timed_matching_replay_uses_pending_gaze_offset(self):
        from io import BytesIO
        from sranipal_linux.readout import iter_readout
        from sranipal_linux.timed_eye_capture import write_header, write_event
        record = BytesIO()
        write_header(record, 'matching-frame-id')
        for opcode, payload, offset in ((0x505,event_wearable(101),900),
                                       (0x505,event_wearable(100),-2500),
                                       (0x50b,event_image(0),3500),
                                       (0x50b,event_image(1),3500)):
            write_event(record,decode_service_message(inner(0x53,0,opcode,payload)),offset)
        record.seek(0)
        row, = iter_readout(record,format='timed-eye')
        self.assertEqual(row['clock_offset_us'], -2500)
        self.assertEqual([img['source_frame'] for img in row['images']], [100,100])
        record.seek(0)
        with self.assertRaisesRegex(ValueError,'conflicts'):
            list(iter_readout(record,format='timed-eye',association='latest-image'))

    def test_closing_during_calibration_marks_outcome_uncertain(self):
        transport=FakeTransport();clock=lambda:10.
        link=ServiceLink(transport,platform_channel=0,clock=clock)
        link.open_platform_channel(20)
        session=EyeSession(link,response_profile='revision',streams=(0x505,))
        session.state=SessionState.STREAMING;session.subscribed=[0x505]
        service=EyeService(session,clock_method='ctrl1',association='latest-image',sync_interval=5,
                           clock=clock,clock_ns=lambda:10000000000,pipeline=object(),publisher=lambda _:None)
        service.state=EyeServiceState.STREAMING
        workflow=service.begin_calibration()
        service.close()
        self.assertEqual(workflow.state,WorkflowState.UNCERTAIN)
        self.assertTrue(transport.closed)

    def test_closing_between_calibration_commands_marks_outcome_uncertain(self):
        transport=FakeTransport();clock=lambda:10.
        link=ServiceLink(transport,platform_channel=0,clock=clock);link.open_platform_channel(20)
        session=EyeSession(link,response_profile='revision',streams=(0x505,))
        session.state=SessionState.STREAMING;session.subscribed=[0x505]
        service=EyeService(session,clock_method='ctrl1',association='latest-image',sync_interval=5,
                           clock=clock,clock_ns=lambda:10000000000,pipeline=object(),publisher=lambda _:None)
        service.state=EyeServiceState.STREAMING;service.next_sync=20
        workflow=service.begin_calibration();command=session.calibration.pending.command
        transport.reads.append(envelope(inner(0x52,command.message_id,command.opcode)))
        service.step(20);self.assertEqual(workflow.state,WorkflowState.COLLECTING)
        service.close();self.assertEqual(workflow.state,WorkflowState.UNCERTAIN)

    def test_service_drives_acknowledged_calibration_and_refuses_early_shutdown(self):
        transport=FakeTransport();clock=lambda:10.
        link=ServiceLink(transport,platform_channel=0,clock=clock)
        link.open_platform_channel(20)
        session=EyeSession(link,response_profile='revision',streams=(0x505,))
        session.state=SessionState.STREAMING;session.subscribed=[0x505]
        session.time_sync.offset=0
        service=EyeService(session,clock_method='ctrl1',association='latest-image',sync_interval=5,
                           clock=clock,clock_ns=lambda:10000000000,pipeline=object(),publisher=lambda _:None)
        service.state=EyeServiceState.STREAMING;service.next_sync=20
        def acknowledge(command,status=0,payload=b''):
            raw=bytearray(inner(0x52,command.message_id,command.opcode,payload))
            struct.pack_into('>I',raw,16,status)
            transport.reads.extend((envelope(raw[:7]),envelope(raw[7:])))
            service.step(20);service.step(20)
        workflow=service.begin_calibration()
        with self.assertRaises(RuntimeError):service.begin_calibration()
        with self.assertRaises(EyeSessionError):service.stop()
        acknowledge(session.calibration.pending.command)
        self.assertEqual(workflow.state,WorkflowState.COLLECTING)
        with self.assertRaises(EyeSessionError):service.stop()
        point=workflow.collect((0.,0.,1.));acknowledge(point,7)
        self.assertFalse(workflow.last_update.accepted);self.assertFalse(workflow.points)
        point=workflow.collect((0.,0.,1.));acknowledge(point)
        compute=workflow.compute(per_eye_results=True)
        acknowledge(compute,payload=b'\x02'+struct.pack('>II',4,3))
        self.assertEqual(workflow.compute_result.per_eye_result,3)
        stop=workflow.stop();acknowledge(stop)
        self.assertEqual(workflow.state,WorkflowState.COMPLETE)
        service.stop()
        identity,opcode=session.pending
        acknowledge(SimpleNamespace(message_id=identity,opcode=opcode))
        self.assertEqual(service.state,EyeServiceState.CLOSED)

    def test_missing_ctrl1_reply_preserves_session_and_last_accepted_offset(self):
        import errno
        from unittest.mock import Mock
        transport=FakeTransport()
        transport.read_tracker_clock_ctrl1=Mock(side_effect=[
            OSError(errno.ETIMEDOUT,'no initial sample'),9000000,
            OSError(errno.ETIMEDOUT,'no periodic sample'),OSError(errno.ENODEV,'tracker removed')])
        now=[10.]
        link=ServiceLink(transport,platform_channel=0,clock=lambda:now[0])
        link.open_platform_channel(30)
        session=EyeSession(link,response_profile='platform-service',streams=(0x505,))
        session.state=SessionState.STREAMING
        session.subscribed=[0x505]
        service=EyeService(session,clock_method='ctrl1',sync_interval=2,clock=lambda:now[0],
                           clock_ns=lambda:10000000000,publisher=lambda frame:None)
        self.addCleanup(service.close)
        service.state=EyeServiceState.STREAMING
        for index in range(3):
            transport.reads.append(envelope(inner(0x53,0,0x505,event_wearable(40+index))))
            frames=service.step(30)
            if index==0:
                self.assertFalse(frames)
                self.assertIsNone(session.time_sync.offset)
            else:
                self.assertEqual([(frame.frame_sequence,frame.timestamp) for frame in frames],
                                 [(40+index,124456)])
                self.assertEqual(session.time_sync.offset,1000000)
                self.assertEqual(len(session.time_sync.samples),1)
            self.assertEqual(service.state,EyeServiceState.STREAMING)
            now[0]+=2
        self.assertEqual(service.rejected_sync_samples,2)
        with self.assertRaises(OSError) as error:service.step(30)
        self.assertEqual(error.exception.errno,errno.ENODEV)
        self.assertEqual(service.state,EyeServiceState.FAILED)
        self.assertTrue(transport.closed)

    def test_requested_sync_accepts_slow_reply_without_publishing_unsynchronized_gaze(self):
        from concurrent.futures import ThreadPoolExecutor
        import errno
        from unittest.mock import Mock
        transport = FakeTransport()
        transport.read_tracker_clock_ctrl1 = Mock(side_effect=[
            9000000, OSError(errno.ETIMEDOUT,'no reply'), 9000000, 9100000])
        link = ServiceLink(transport,platform_channel=0,clock=lambda:10.)
        link.open_platform_channel(20.)
        session = EyeSession(link,response_profile='platform-service',streams=(0x505,))
        session.state = SessionState.STREAMING
        session.subscribed = [0x505]
        stamps = iter((10000000,10006001,10007000,10008000,10014000,10015000,10022000))
        with EyeService(session,clock_method='ctrl1',sync_interval=100,clock=lambda:10.,
                        clock_ns=lambda:next(stamps)*1000,publisher=lambda _:None) as service, ThreadPoolExecutor(1) as pool:
            service.state = EyeServiceState.STREAMING
            service.timesync_attempt_limit = 1
            for index, success in enumerate((True,False,True,True)):
                request = pool.submit(service.timesync_requests.request)
                self.assertTrue(service.timesync_requests.requested.wait(.25))
                transport.reads.append(envelope(inner(0x53,0,0x505,event_wearable(index))))
                frames = service.step(20.)
                self.assertEqual(request.result(timeout=1),success)
                if index < 2:
                    self.assertIsNone(session.time_sync.offset)
                    self.assertFalse(frames)
                else:
                    self.assertEqual(session.time_sync.offset,1011000)
                    self.assertEqual(len(frames),1)
            self.assertEqual(session.time_sync.last_sample.delay,7000)
            self.assertEqual(session.time_sync.selected_sample.delay,6000)
            self.assertEqual(service.rejected_sync_samples,3)
            self.assertEqual(transport.read_tracker_clock_ctrl1.call_count,4)

    def test_fragmented_session_to_native_eye_getter_and_shutdown(self):
        self.check_fragmented_session(foveated_status=0)

    def test_foveated_rejection_preserves_native_tracking_and_shutdown(self):
        self.check_fragmented_session(foveated_status=17)

    def test_default_camera_buffer_through_native_getters(self):
        self.check_fragmented_session(foveated_status=0, default_buffer=True)

    def check_fragmented_session(self, foveated_status, default_buffer=False):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.Initial.argtypes=[C.c_int32,C.c_void_p]
        native.GetEyeData_v2.argtypes=[C.POINTER(EyeDataV2)]
        transport=FakeTransport();now=[10.];clock=lambda:now[0]
        link=ServiceLink(transport,platform_channel=0,clock=clock)
        link.open_platform_channel(20)
        image_stream = 0x50b if default_buffer else 0x508
        streams = (0x505, image_stream)
        fields={k:EYE_RUNTIME_FIELDS[k] for k in streams}
        fields[0x505]+= (28,29)
        fields[0x509]=(1,2,3,4,5,6)
        session = EyeSession(link, response_profile='platform-service' if default_buffer else 'revision',
                             streams=(*streams, 0x509), stream_fields=fields,
                             optional_foveated=True, discover_stream_types=default_buffer)
        service=EyeService(session,clock_method='ctrl1',sync_interval=5,
                           **({} if default_buffer else {'association':'matching-frame-id'}),
                           clock=clock,clock_ns=lambda:10000000000,publish_eye_image=True)
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            service.enable_diagnostics(directory=directory)
            self.addCleanup(service.close)
            service.start()
            expected_streams = iter((0x505,image_stream,0x509))
            teardown = iter((0x509,image_stream,0x505) if foveated_status==0 else (image_stream,0x505))
            def respond(opcode,payload=b'',status=0):
                request = decode_service_message(transport.writes[-1][8:])
                self.assertEqual(request.opcode, opcode)
                if opcode in (1220,1230):
                    stream = next(expected_streams if opcode == 1220 else teardown)
                    self.assertEqual(request.payload[:9],uint(stream))
                message=inner(0x52,request.message_id,opcode,payload,status)
                # Split each service message across two source-protocol envelopes.
                transport.reads.extend((envelope(message[:7]),envelope(message[7:])))
                self.assertEqual(service.step(20),());self.assertEqual(service.step(20),())
            respond(1000,uint(65543 if default_buffer else 65544))
            if default_buffer:
                respond(1600,uint(0)+uint(0)+uint(0))
            respond(1420,unit())
            if default_buffer:
                respond(1330,tracker_property())
                respond(1490)
            if default_buffer:
                from test_stream_catalog import catalog
                respond(1200, catalog(*((stream_id,b'',b'',0) for stream_id in (*streams,0x509))))
                respond(1220)
                respond(1900,uint(1001)+uint(0)+blob(b'challenge'));respond(1911)
                respond(1220);respond(1915)
            else:
                respond(1900,uint(1001)+uint(0)+blob(b'challenge'));respond(1911)
                respond(1220);respond(1220)
            if default_buffer:
                # The first eye arrives after its subscription, while the
                # foveated subscription is pending. No gaze frame is published.
                transport.reads.append(envelope(inner(0x53,0,image_stream,event_image(0))))
                self.assertEqual(service.step(20),())
                self.assertEqual(service.runtime.frames_published,0)
            respond(1220,status=foveated_status)
            if not default_buffer:respond(1915)
            self.assertEqual(service.state,EyeServiceState.STREAMING)
            self.assertEqual(session.time_sync.offset,1000000)
            from sranipal_linux.runtime_host import RuntimeHost
            host = RuntimeHost(service)
            with ExitStack() as cleanup:
                master, _ = host.start(0, 0)
                cleanup.callback(host.close)
                cleanup.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(master),
                                                 SRANIPAL_LINUX_EYE_ENABLED="1"))
                cleanup.callback(native.SRanipalLinux_DestroyRuntimeConnection)
                self.assertEqual(native.Initial(2,None),0)
                cleanup.callback(native.Release, 2)
                self.assertEqual(native.Initial(0,None),0)
                cleanup.callback(native.Release, 0)
                vector=desc(0x31f42)+typed(3,struct.pack('>i',65536))*3
                foveated_fields=(typed(6,struct.pack('>Q',456)),uint(2),vector,vector,vector,
                                 typed(3,struct.pack('>i',32768)))
                foveated=desc((6<<16)|0xbb8)+b''.join(desc(0x20bb9)+uint(i)+v
                                                       for i,v in enumerate(foveated_fields,1))
                if default_buffer:
                    # Gaze precedes the first complete stereo pair. Verify the native SDK
                    # sees measured data alongside the fresh camera buffer.
                    transport.reads.append(envelope(inner(0x53,0,0x505,event_wearable(99))))
                    first,=service.step(20)
                    initial=EyeDataV2()
                    self.assertEqual(native.GetEyeData_v2(C.byref(initial)),0)
                    self.assertEqual(bytes(initial),bytes(first))
                    self.assertEqual((initial.frame_sequence,initial.timestamp),(99,124456))
                    self.assertTrue(initial.verbose.left.validity)
                    native.GetEyeDataAndImage.argtypes=[C.POINTER(EyeData),C.POINTER(C.c_void_p),
                                                        C.POINTER(C.POINTER(C.c_float))]
                    pixels=(C.c_ubyte*20000).from_buffer_copy(b'X'*20000)
                    image_pointer=C.cast(pixels,C.c_void_p)
                    weights=(C.c_float*6)()
                    weights_pointer=C.cast(weights,C.POINTER(C.c_float))
                    self.assertEqual(native.GetEyeDataAndImage(C.byref(EyeData()),C.byref(image_pointer),
                                                               C.byref(weights_pointer)),0)
                    self.assertEqual(bytes(pixels),bytes(20000))
                events=[inner(0x53,0,image_stream,event_image(0)),inner(0x53,0,0x509,foveated),inner(0x53,0,0x505,event_wearable()),inner(0x53,0,image_stream,event_image(1))]
                if default_buffer:
                    # A completed image pair becomes visible on the next gaze sample.
                    events.pop(0)  # The first eye already arrived during startup.
                    events[-2],events[-1]=events[-1],events[-2]
                events.append(inner(0x53,0,0x509,foveated[:-1]))
                for event in events:
                    # Split inner packets and USB reads at unrelated boundaries.
                    for offset in range(0,len(event),10000):
                        wire=envelope(event[offset:offset+10000]);transport.reads.extend((wire[:13],wire[13:]))
                frames=[]
                while transport.reads:frames.extend(service.step(20))
                self.assertEqual(len(frames),1);self.assertEqual((frames[0].frame_sequence,frames[0].timestamp),(100,124456))
                from sranipal_linux.live_readout import read_live_frame
                live=read_live_frame('eye',directory=directory)
                self.assertIsNotNone(live);self.assertEqual(bytes(live.data),bytes(frames[0]))
                received=EyeDataV2();self.assertEqual(native.GetEyeData_v2(C.byref(received)),0)
                self.assertEqual(bytes(received),bytes(frames[0]))
                from sranipal_linux.eye_diagnostics import read_status
                expected={'valid':True,'value':12.5,'source_timestamp':123456789}
                status=read_status(directory=directory)
                timing=status['last_publication']
                self.assertEqual(timing['frame_sequence'],received.frame_sequence)
                self.assertEqual(timing['sdk_timestamp_ms'],received.timestamp)
                self.assertEqual((timing['wearable_source_timestamp'],timing['wearable_adjusted_timestamp']),
                                 (123456789,124456789))
                self.assertEqual(timing['images'],[{'eye_id':i,'source_frame':100,'source_timestamp':123+i}
                                                   for i in (0,1)])
                self.assertLessEqual(timing['publication_complete_monotonic_ns'], status['snapshot_monotonic_ns'])
                self.assertEqual(status['wearable_convergence'], expected)
                self.assertEqual(status['subscribed_streams'], [0x505,image_stream] if foveated_status else [0x505,image_stream,0x509])
                self.assertEqual(status['foveated_subscription_error'],foveated_status or None)
                self.assertEqual(status['foveated_samples'], int(foveated_status==0))
                self.assertEqual(status['rejected_foveated_events'], int(foveated_status==0))
                record=struct.pack('<QI24x4f',456,2,1.,1.,1.,.5)
                self.assertEqual(status['foveated_callback_hex'],None if foveated_status else record.hex())
                from sranipal_linux.readout import wearable_readout
                capture = wearable_readout(decode_service_message(inner(0x53,0,0x505,event_wearable())))
                self.assertEqual(capture['wearable_convergence'], expected)
                self.assertEqual(capture['combined']['validity'], received.verbose.combined.eye.validity)
                self.assertFalse(received.verbose.combined.convergence_valid)
                native.GetEyeDataAndImage.argtypes = [C.POINTER(EyeData), C.POINTER(C.c_void_p),
                                                       C.POINTER(C.POINTER(C.c_float))]
                raw = EyeData()
                image = (C.c_ubyte * 20000)()
                values = (C.c_float * 6)()
                image_ptr = C.cast(image, C.c_void_p)
                values_ptr = C.cast(values, C.POINTER(C.c_float))
                self.assertEqual(native.GetEyeDataAndImage(C.byref(raw), C.byref(image_ptr), C.byref(values_ptr)), 0)
                self.assertEqual(bytes(image), (bytes([1])*100 + bytes([2])*100)*100)
                self.assertEqual((raw.frame_sequence, raw.timestamp, raw.no_user),
                                 (received.frame_sequence, received.timestamp, received.no_user))
                self.assertEqual(list(values)[2:], [received.verbose.left.openness, received.verbose.right.openness,
                                                    received.left_expression.wide, received.right_expression.wide])
            service.stop();respond(1230);respond(1230)
            if foveated_status==0:respond(1230)
            self.assertEqual(service.state,EyeServiceState.CLOSED)
            self.assertIsNone(read_live_frame('eye',directory=directory))
            self.assertEqual(transport.calls,[('open',0),('clock',),('close',0)])
            self.assertTrue(transport.closed)

    def test_invalid_wearable_payload_between_two_frames_keeps_stream_and_history(self):
        from io import BytesIO
        from sranipal_linux.readout import iter_readout, sdk_eye_values
        from sranipal_linux.eye_diagnostics import read_status
        transport = FakeTransport()
        link = ServiceLink(transport, platform_channel=0, clock=lambda:10.)
        link.open_platform_channel(20)
        session = EyeSession(link, response_profile='platform-service', streams=(0x505,))
        session.state = SessionState.STREAMING
        session.subscribed = [0x505]
        messages = [inner(0x53, 0, 0x505, payload) for payload in
                    (event_wearable(1), event_wearable(2)[:-1], event_wearable(3))]
        with tempfile.TemporaryDirectory() as directory, EyeService(
                session, clock_method='ctrl1', sync_interval=2, clock=lambda:10.,
                clock_ns=lambda:10_000_000_000, publisher=lambda _:None) as service:
            service.state = EyeServiceState.STREAMING
            service.enable_diagnostics(directory=directory)
            recording = BytesIO()
            service.event_capture = recording
            # Two worker passes keep both valid samples in predictor history.
            transport.reads.extend([envelope(messages[0]), envelope(b''.join(messages[1:]))])
            frames = service.step(20) + service.step(20)
            self.assertEqual([frame.frame_sequence for frame in frames], [1, 3])
            status = read_status(directory=directory)
            self.assertEqual(status['service_state'], 'streaming')
            self.assertEqual(status['streaming_wearable_events'], 3)
            self.assertEqual(status['rejected_wearable_samples'], 1)
            self.assertTrue(status['last_wearable_decode_error'])
            self.assertEqual(recording.getvalue(), b''.join(messages))
            for wire in (recording.getvalue(), messages[0]+messages[2]):
                replay = iter_readout(BytesIO(wire), format='service', sdk_clock_offset_us=session.time_sync.offset)
                for row, frame in zip(replay, frames, strict=True):
                    values = sdk_eye_values(frame)
                    self.assertEqual({key:row[key] for key in values}, values)

    def test_bad_limited_images_preserve_pending_eye_and_next_sdk_preview(self):
        from io import BytesIO
        from sranipal_linux.eye_diagnostics import read_status
        from sranipal_linux.readout import iter_readout, sdk_eye_values
        transport = FakeTransport()
        link = ServiceLink(transport, platform_channel=0, clock=lambda:10.)
        link.open_platform_channel(20)
        session = EyeSession(link, response_profile='platform-service', streams=(0x505,0x50b))
        session.state = SessionState.STREAMING
        session.subscribed = [0x505,0x50b]
        previews = []
        def publish(frame, *, eye_aux):
            previews.append(eye_aux[224:20224])
        left = inner(0x53,0,0x50b,event_image(0))
        right = inner(0x53,0,0x50b,event_image(1))
        bad_eye = inner(0x53,0,0x50b,event_image(2))
        truncated = inner(0x53,0,0x50b,event_image(1)[:-1])
        gaze = inner(0x53,0,0x505,event_wearable(100))
        wire = left + truncated + bad_eye + right + gaze
        with tempfile.TemporaryDirectory() as directory, EyeService(
                session, clock_method='ctrl1', sync_interval=2, association='matching-frame-id',
                clock=lambda:10., clock_ns=lambda:10_000_000_000, publisher=publish,
                publish_eye_image=True) as service:
            service.state = EyeServiceState.STREAMING
            service.enable_diagnostics(directory=directory)
            recording = BytesIO()
            service.event_capture = recording
            transport.reads.append(envelope(wire))
            frame, = service.step(20)
            self.assertEqual(recording.getvalue(), wire)
            self.assertEqual(previews, [(bytes([1])*100 + bytes([2])*100)*100])
            status = read_status(directory=directory)
            self.assertEqual(status['service_state'], 'streaming')
            self.assertEqual(status['streaming_image_events'], 4)
            self.assertEqual(status['rejected_image_events'], 2)
            self.assertIn('200x200 eye region', status['last_image_decode_error'])
            for capture in (wire, left + right + gaze):
                row, = iter_readout(BytesIO(capture), format='service', association='matching-frame-id',
                                    sdk_clock_offset_us=session.time_sync.offset)
                expected = sdk_eye_values(frame)
                self.assertEqual({key:row[key] for key in expected}, expected)
