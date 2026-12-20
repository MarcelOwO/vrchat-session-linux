import unittest
from types import SimpleNamespace
from sranipal_linux.eye_service import EyeService,EyeServiceState
from sranipal_linux.eye_session import SessionState
from test_eye_runtime import pair,sample,packet

class FakeSession:
    def __init__(self):
        self.state=SessionState.NEW;self.time_sync=SimpleNamespace(offset=None)
        self.calls=[];self.events=[];self.accept=True;self.closed=False;self.fail=False
    def start(self):self.calls.append('start');self.state=SessionState.NEGOTIATING
    def poll(self,deadline):
        self.calls.append('poll')
        if self.fail:raise OSError('read failed')
        if self.state==SessionState.NEGOTIATING:self.state=SessionState.STREAMING
        elif self.state==SessionState.STOPPING:self.state=SessionState.CLOSED
        events=self.events;self.events=[];return events
    def synchronize_ctrl1_clock(self,deadline,*,clock_ns):
        self.calls.append('sync-ctrl1')
        if self.accept:self.time_sync.offset=10
        return self.accept
    def synchronize_legacy_clock(self,deadline,*,clock_ns):
        self.calls.append('sync-legacy')
        if self.accept:self.time_sync.offset=10
        return self.accept
    def decode_limited_pair(self,packet):return packet.value
    def decode_timed_htc_sample(self,packet):return packet.value
    def stop(self):self.calls.append('stop');self.state=SessionState.STOPPING
    def close(self):self.closed=True;self.state=SessionState.CLOSED

class Pipeline:
    def process(self,image,measurement,**kwargs):return kwargs

class EyeServiceTests(unittest.TestCase):
    def service(self,session,now,**kwargs):
        return EyeService(session,clock_method=kwargs.get('method','ctrl1'),association='matching-frame-id',
            sync_interval=5,pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:now[0],clock_ns=lambda:int(now[0]*1e9))
    def test_lifecycle_sync_publication_and_graceful_stop(self):
        session=FakeSession();now=[0.];service=self.service(session,now)
        self.assertEqual(session.calls,[])
        service.start();self.assertEqual(session.calls,['start'])
        session.events=[packet(0x508,pair(10)),packet(0x505,sample(10,33))]
        self.assertEqual(service.step(100),({'frame_sequence':10,'timestamp_ms':33},))
        self.assertEqual(session.calls,['start','poll','sync-ctrl1'])
        service.step(100);self.assertEqual(session.calls.count('sync-ctrl1'),1)
        now[0]=5;service.step(100);self.assertEqual(session.calls.count('sync-ctrl1'),2)
        service.stop();self.assertEqual(service.state,EyeServiceState.STOPPING)
        service.step(100);self.assertEqual(service.state,EyeServiceState.CLOSED);self.assertTrue(session.closed)
    def test_rejected_sync_retains_images_and_drops_only_unsynchronized_gaze(self):
        session=FakeSession();session.accept=False;now=[0.];service=self.service(session,now,method='legacy')
        session.decode_event=lambda event:event.value
        service.start();session.events=[packet(0x508,pair(1)),packet(0x509,bytes(52)),packet(0x505,sample(1))]
        self.assertEqual(service.step(100),());self.assertEqual(service.rejected_sync_samples,1)
        self.assertIn(1,service.runtime.images);self.assertFalse(service.runtime.measurements)
        self.assertEqual(service.runtime.latest_foveated_record, bytes(52))
        self.assertEqual(service.runtime.foveated_samples, 1)
        session.accept=True;now[0]=5;session.events=[packet(0x505,sample(1))]
        self.assertEqual(len(service.step(100)),1);self.assertEqual(session.calls.count('sync-legacy'),2)
        self.assertEqual((service.streaming_image_events,service.streaming_wearable_events,
                          service.unsynchronized_measurements,service.clock_age_dropped_measurements),(1,2,1,0))
        service.close()
    def test_htc_buffer_keeps_stereo_pair_while_clock_sync_is_pending(self):
        session=FakeSession()
        session.accept=False
        now=[0.]
        service=EyeService(session,clock_method='ctrl1',sync_interval=5,pipeline=Pipeline(),
                           publisher=lambda _:None,clock=lambda:now[0])
        self.addCleanup(service.close)
        service.start()
        captured=pair(7,8)
        session.events=[packet(0x508,captured),packet(0x505,sample(9))]
        self.assertEqual(service.step(100),())
        self.assertIs(service.runtime.latest_image,captured)
        self.assertEqual(service.runtime.frames_published,0)
        session.accept=True
        now[0]=5
        session.events=[packet(0x505,sample(10,33))]
        self.assertEqual(service.step(100),({'frame_sequence':10,'timestamp_ms':33},))
        self.assertEqual([i['source_frame'] for i in service.runtime.last_publication['images']],[7,8])

    def test_htc_worker_stages_once_after_all_callbacks_in_one_poll(self):
        from sranipal_linux.tobii_wearable import DecodeError

        session = FakeSession()
        def decode(event):
            if event.value is None:
                raise DecodeError('invalid wearable fixture')
            return event.value
        session.decode_timed_htc_sample = decode
        service = EyeService(session, clock_method='ctrl1', sync_interval=5, pipeline=Pipeline(),
                             publisher=lambda _: None, clock=lambda: 0.)
        self.addCleanup(service.close)
        service.start()
        self.assertEqual(service.step(100), ())
        session.events = [packet(0x505, sample(sequence)) for sequence in range(10, 17)]
        session.events.extend([packet(0x508, pair(50, 51)), packet(0x505, None)])
        self.assertEqual(service.step(100), ({'frame_sequence': 16, 'timestamp_ms': 10},))
        self.assertEqual([eye['source_frame'] for eye in service.runtime.last_publication['images']], [50, 51])
        self.assertEqual(service.streaming_wearable_events, 8)
        self.assertEqual(service.runtime.rejected_wearable_samples, 1)
        session.events = [packet(0x508, pair(60, 61))]
        self.assertEqual(service.step(100), ())
        self.assertEqual(service.step(100), ())
        session.events = [packet(0x505, sample(17))]
        self.assertEqual(service.step(100), ({'frame_sequence': 17, 'timestamp_ms': 10},))
        self.assertEqual([eye['source_frame'] for eye in service.runtime.last_publication['images']], [60, 61])

    def test_clock_age_uses_selected_offset_sample_and_resumes_on_refresh(self):
        from sranipal_linux.time_sync import TimeSyncEstimator
        session = FakeSession()
        session.time_sync = TimeSyncEstimator()
        now = [1_000_000]
        service = EyeService(session,clock_method='ctrl1',sync_interval=5,pipeline=Pipeline(),
                             publisher=lambda _:None,clock=lambda:now[0]/1e6,
                             clock_ns=lambda:now[0]*1000,max_clock_age=.5)
        self.addCleanup(service.close)
        session.state = SessionState.STREAMING
        service.state = EyeServiceState.STREAMING
        service.next_sync = 20
        session.time_sync.update(999999,1000000,800000)
        now[0] += 500000
        session.events = [packet(0x505,sample(1))]
        self.assertEqual(len(service.step(10)),1)
        now[0] += 1
        session.time_sync.update(now[0]-1000,now[0],900000)
        captured = pair(2)
        session.events = [packet(0x508,captured),packet(0x505,sample(2))]
        self.assertEqual(service.step(10),())
        self.assertIs(service.runtime.latest_image,captured)
        self.assertEqual(service.clock_age_dropped_measurements,1)
        session.time_sync.update(now[0],now[0],900001)
        session.events = [packet(0x505,sample(3))]
        self.assertEqual(len(service.step(10)),1)

    def test_read_failure_closes_and_stops_service(self):
        session=FakeSession();service=self.service(session,[0.]);service.start();session.fail=True
        with self.assertRaises(OSError):service.step(100)
        self.assertEqual(service.state,EyeServiceState.FAILED);self.assertTrue(session.closed)
        with self.assertRaises(RuntimeError):service.step(100)
    def test_invalid_configuration_has_no_io(self):
        session=FakeSession()
        for interval in (0,-1,float('nan'),True):
            with self.assertRaises(ValueError):EyeService(session,clock_method='ctrl1',association='matching-frame-id',sync_interval=interval,pipeline=Pipeline())
        self.assertEqual(session.calls,[])

    def test_service_applies_image_freshness_to_session_pairing(self):
        from sranipal_linux.eye_session import EyeSession
        from test_eye_session import Link
        session=EyeSession(Link(),response_profile='revision')
        service=EyeService(session,clock_method='ctrl1',association='latest-image',sync_interval=5,
                           pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:1.,max_image_age=.25)
        self.assertEqual(session.limited_images.max_pending_age,.25)
        self.assertEqual(service.runtime.max_image_age,.25)
        service.close()

    def test_expired_poll_budget_defers_sync_without_failing_session(self):
        session=FakeSession();now=[0.];service=self.service(session,now);service.start()
        original=session.poll
        def poll(deadline):
            result=original(deadline);now[0]=deadline;return result
        session.poll=poll
        self.assertEqual(service.step(1.),())
        self.assertEqual(service.state,EyeServiceState.STREAMING)
        self.assertNotIn('sync-ctrl1',session.calls)
        now[0]=1.1;session.poll=original
        self.assertEqual(service.step(2.),())
        self.assertIn('sync-ctrl1',session.calls)
        service.close()

    def test_ctrl1_deadline_race_defers_sync_without_closing(self):
        from sranipal_linux.usb_transport import UsbDeadlineExpired
        session=FakeSession();now=[0.];service=self.service(session,now);service.start()
        original=session.synchronize_ctrl1_clock
        def expired(deadline,*,clock_ns):
            now[0]=deadline
            raise UsbDeadlineExpired('not submitted')
        session.synchronize_ctrl1_clock=expired
        self.assertEqual(service.step(1.),())
        self.assertEqual(service.state,EyeServiceState.STREAMING)
        self.assertIsNone(service.next_sync);self.assertFalse(session.closed)
        now[0]=1.1;session.synchronize_ctrl1_clock=original
        service.step(2.)
        self.assertIsNotNone(session.time_sync.offset)
        service.close()

    def test_legacy_clock_expiry_before_out_keeps_streaming_and_offset(self):
        from sranipal_linux.usb_transport import LegacyClockNotSubmitted
        now = [0.]
        session = FakeSession()
        service = self.service(session,now,method='legacy')
        self.addCleanup(service.close)
        service.start()
        service.step(1.)
        now[0] = 6.
        original = session.synchronize_legacy_clock
        def expired(deadline, *, clock_ns):
            now[0] = deadline
            raise LegacyClockNotSubmitted('no OUT transfer')
        session.synchronize_legacy_clock = expired
        service.step(7.)
        self.assertEqual(service.state,EyeServiceState.STREAMING)
        self.assertEqual(session.time_sync.offset,10)
        session.synchronize_legacy_clock = original
        service.step(8.)
        service.step(8.)
        self.assertEqual(session.calls.count('sync-legacy'),2)

    def test_legacy_deadline_expiry_is_not_silently_retried(self):
        from sranipal_linux.usb_transport import UsbDeadlineExpired
        for error in (UsbDeadlineExpired('unspecified transfer phase'), TimeoutError('request sent')):
            with self.subTest(error=error):
                session=FakeSession();service=self.service(session,[0.],method='legacy');service.start()
                calls = []
                def expired(deadline,*,clock_ns):
                    calls.append(deadline)
                    raise error
                session.synchronize_legacy_clock=expired
                with self.assertRaises(type(error)):service.step(1.)
                self.assertEqual(service.state,EyeServiceState.FAILED)
                self.assertTrue(session.closed)
                with self.assertRaises(RuntimeError):service.step(2.)
                self.assertEqual(len(calls),1)

    def test_dispatcher_runs_on_step_and_blocks_shutdown_during_calibration(self):
        from sranipal_linux.calibration import CalibrationSession,CalibrationReply
        session=FakeSession();session.calibration=CalibrationSession()
        session.calibrate=lambda operation,*args:getattr(session.calibration,operation)(*args)
        original_poll=session.poll
        def poll(deadline):
            events=original_poll(deadline)
            pending=session.calibration.pending
            if pending:
                command=pending.command
                session.calibration.accept(CalibrationReply(command.message_id,command.opcode,0))
            return events
        session.poll=poll
        service=self.service(session,[0.]);service.start();service.step(100)
        box=service.enable_calibration_dispatcher();box.submit(8)
        with self.assertRaises(RuntimeError):service.stop()
        with self.assertRaises(RuntimeError):service.begin_calibration()
        service.step(100);self.assertEqual(box.take_result().device_status,0)
        with self.assertRaises(RuntimeError):service.stop()
        box.submit(12);service.step(100)
        self.assertEqual(box.take_result().device_status,0)
        service.stop()
        with self.assertRaises(RuntimeError):box.submit(8)
        service.step(100);self.assertEqual(service.state,EyeServiceState.CLOSED)

    def test_maintenance_and_workflow_do_not_steal_each_others_replies(self):
        from sranipal_linux.calibration import CalibrationSession,CalibrationReply
        from sranipal_linux.calibration_workflow import WorkflowState
        session=FakeSession();session.calibration=CalibrationSession()
        session.calibrate=lambda operation,*args,**kwargs:getattr(session.calibration,operation)(*args,**kwargs)
        service=self.service(session,[0.]);service.start();service.step(100)
        maintenance=service.maintenance()
        pending=maintenance.set_ipd(.064)
        # Even an already-acknowledged request remains owned until advance().
        session.calibration.accept(CalibrationReply(pending.message_id,pending.opcode,0))
        with self.assertRaisesRegex(RuntimeError,'maintenance'):service.begin_calibration()
        maintenance.advance()
        workflow=service.begin_calibration()
        pending=session.calibration.pending.command
        session.calibration.accept(CalibrationReply(pending.message_id,pending.opcode,0))
        with self.assertRaisesRegex(RuntimeError,'workflow'):maintenance.set_ipd(.064)
        with self.assertRaisesRegex(RuntimeError,'workflow'):service.maintenance()
        workflow.advance();self.assertEqual(workflow.state,WorkflowState.COLLECTING)
        pending=workflow.stop()
        session.calibration.accept(CalibrationReply(pending.message_id,pending.opcode,0))
        # Do not overwrite stop's reply before the workflow consumes it.
        with self.assertRaisesRegex(RuntimeError,'workflow'):maintenance.set_ipd(.064)
        workflow.advance();self.assertEqual(workflow.state,WorkflowState.CANCELLED)
        maintenance.set_ipd(.064)
        service.close()

    def test_failed_shutdown_reopens_idle_dispatcher(self):
        from sranipal_linux.calibration import CalibrationSession
        session=FakeSession();session.calibration=CalibrationSession()
        service=self.service(session,[0.]);service.start();service.step(100)
        box=service.enable_calibration_dispatcher()
        def fail_stop():raise RuntimeError('no unsubscribe was sent')
        session.stop=fail_stop
        with self.assertRaises(RuntimeError):service.stop()
        self.assertEqual(service.state,EyeServiceState.STREAMING)
        box.submit(8);self.assertTrue(box.busy)
        service.close()

    def test_operator_reconciliation_runs_on_service_step_without_usb_command(self):
        from sranipal_linux.calibration import CalibrationSession,CalibrationState
        session=FakeSession();session.calibration=CalibrationSession()
        service=self.service(session,[0.]);service.start();service.step(100)
        box=service.enable_calibration_dispatcher();session.calibration.state=CalibrationState.UNCERTAIN
        before=list(session.calls);box.submit_reconciliation(False)
        self.assertEqual(session.calibration.state,CalibrationState.UNCERTAIN)
        service.step(100)
        self.assertEqual(session.calibration.state,CalibrationState.IDLE)
        self.assertEqual(box.take_result().outcome,'reconciled')
        self.assertEqual(session.calls[len(before):],['poll'])
        service.stop();service.step(100);service.close()
