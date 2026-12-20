import ctypes as C
import os
import struct
import tempfile
from types import SimpleNamespace
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch
from sranipal_linux.eye_runtime import EyeRuntime,EyeRuntimeState
from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.frames import EyeDataV2,publish
from sranipal_linux.limited_image_conversion import LimitedImage,LimitedPair

class Session:
    def __init__(self):self.closed=False;self.events=[]
    def decode_limited_pair(self,packet):return packet.value
    def decode_timed_htc_sample(self,packet):return packet.value
    def poll(self,deadline):events=self.events;self.events=[];return events
    def close(self):self.closed=True

def packet(opcode,value):return SimpleNamespace(message=SimpleNamespace(opcode=opcode),value=value)
def pair(first,second=None):
    if second is None:second=first
    return LimitedPair(LimitedImage(0,first,0,bytes(10000)),LimitedImage(1,second,0,bytes(10000)))
def sample(sequence,timestamp=10):return HtcCallbackSample(sequence,timestamp,bytes(200))

class EyeRuntimeTests(unittest.TestCase):
    def test_status_follows_running_predictors_bypass_and_object_lifetime(self):
        from sranipal_linux.eye_status import PredictorStatusState
        now = [2_000_000_000]
        active = [(frozenset(), 0)]
        reports = []
        state = PredictorStatusState()
        runtime = EyeRuntime(Session(), publish_eye_image=True, publisher=lambda *args, **kwargs: None)
        self.addCleanup(runtime.close)
        runtime.configure_tracking_status(lambda report:reports.append(report) or 0, clock_ns=lambda:now[0],
                                          state=state, active_modules=lambda:active[0])
        def frame(when, kinds, generation=0):
            now[0] = when
            active[0] = (frozenset(kinds), generation)
            runtime.consume(packet(0x505, sample(runtime.frames_published + 1)))
        frame(2_000_000_000, ())
        self.assertEqual(reports, [])
        frame(2_000_000_000, (14,))
        self.assertEqual(len(reports), 1)
        frame(2_000_000_001, (12,14))
        self.assertEqual(len(reports), 2)
        runtime.set_prediction_bypass(14, True)
        frame(3_000_000_002, (12,14))
        self.assertEqual(len(reports), 3)
        self.assertEqual((state.v2_index,state.legacy.history.index), (2,2))
        runtime.set_prediction_bypass(12, True)
        frame(5_000_000_000, (12,14))
        self.assertEqual(len(reports), 3)
        runtime.set_prediction_bypass(14, False)
        frame(5_000_000_001, (12,14))
        self.assertEqual(len(reports), 4)
        self.assertEqual((state.v2_index,state.legacy.history.index), (3,2))
        # A new v2 module at nearly the same time has a fresh last-send
        # clock, a cleared history and the process-wide index.
        frame(5_000_000_002, (14,), 1)
        self.assertEqual(len(reports), 5)
        self.assertEqual(state.v2_index, 4)
        self.assertEqual(runtime._tracking_status.v2.scheduler.history.histories[0][1:4], (0,0,0))
        # Reacquiring the device preserves predictor histories and send clocks;
        # only the controller's connection-specific sender is replaced.
        runtime.set_prediction_bypass(12, False)
        frame(5_000_000_003, (12,), 1)
        self.assertEqual(len(reports), 6)
        previous = state.legacy.last_success_ns
        runtime.close()
        runtime = EyeRuntime(Session(), publish_eye_image=True, publisher=lambda *args, **kwargs:None)
        self.addCleanup(runtime.close)
        runtime.configure_tracking_status(lambda report:reports.append(report) or 0, clock_ns=lambda:now[0],
                                          state=state, active_modules=lambda:active[0])
        frame(previous+1_000_000_000, (12,14))
        self.assertEqual(len(reports), 7)
        self.assertEqual((state.v2_index,state.legacy.history.index), (5,4))

    def test_status_standalone_without_image_api_and_uncertain_send(self):
        from sranipal_linux.eye_status import PredictorStatusState
        state = PredictorStatusState()
        reports = []
        def sender(report):
            reports.append(report)
            raise OSError('unknown send result')
        runtime = EyeRuntime(Session(), publisher=lambda frame:None)
        runtime.configure_tracking_status(sender, clock_ns=lambda:2_000_000_000, state=state)
        with self.assertRaisesRegex(OSError, 'unknown send result'):
            runtime.consume(packet(0x505, sample(1)))
        self.assertEqual(runtime.state, EyeRuntimeState.FAILED)
        self.assertEqual(runtime.frames_published, 0)
        self.assertEqual((state.v2_index,state.legacy.history.index), (1,0))
        self.assertEqual(reports[0][46], 0x10)
        self.assertEqual(len(reports), 1)
        runtime.close()

    def test_eye_image_api_uses_unprojected_measurement_and_matching_image(self):
        from sranipal_linux.frames import EyeData,Verbose
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.Initial.argtypes=[C.c_int32,C.c_void_p]
        native.GetEyeDataAndImage.argtypes=[C.POINTER(EyeData),C.POINTER(C.c_void_p),C.POINTER(C.c_void_p)]
        class Pipeline:
            def process_with_result(self,image,measurement,**kwargs):
                frame=EyeDataV2();frame.frame_sequence=kwargs['frame_sequence'];frame.timestamp=kwargs['timestamp_ms']
                frame.verbose=measurement.verbose;frame.verbose.left.openness=.125
                return frame,SimpleNamespace(processed=(1.,2.,3.,4.,5.,6.) + (0.,)*24)
        measurement=Verbose();measurement.left.openness=.75
        first=LimitedImage(0,7,0,bytes([2])*10000);second=LimitedImage(1,7,0,bytes([3])*10000)
        selected=LimitedPair(first,second)
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            runtime=EyeRuntime(Session(),association='latest-image',pipeline=Pipeline(),publish_eye_image=True)
            runtime.consume(packet(0x508,selected));runtime.consume(packet(0x505,HtcCallbackSample(7,31,bytes(measurement))))
            self.assertEqual(native.Initial(0,None),0)
            try:
                image=(C.c_ubyte*20008)(*([0xa5]*20008));values=(C.c_float*7)(*([99.]*7))
                imageptr=C.c_void_p(C.addressof(image));valuesptr=C.c_void_p(C.addressof(values));data=EyeData()
                self.assertEqual(native.GetEyeDataAndImage(C.byref(data),C.byref(imageptr),C.byref(valuesptr)),0)
                self.assertEqual((data.no_user,data.frame_sequence,data.timestamp),(1,7,31))
                self.assertEqual(data.verbose.left.openness,.75)
                self.assertEqual(bytes(image[:20000]),selected.packed().tobytes())
                self.assertEqual(bytes(image[20000:]),b'\xa5'*8)
                self.assertEqual(list(values),[1.,2.,3.,4.,5.,6.,99.])
                publish(EyeDataV2())
                self.assertEqual(native.GetEyeDataAndImage(C.byref(data),C.byref(imageptr),C.byref(valuesptr)),13)
            finally:native.Release(0);runtime.close()

    def test_convergence_observation_available_without_image_and_cleared_on_close(self):
        from sranipal_linux.eye_measurements import WearableConvergence
        runtime=EyeRuntime(Session(),association='latest-image',pipeline=object(),publisher=lambda _:None)
        convergence=WearableConvergence(True,12.5,99)
        self.assertIsNone(runtime.consume(packet(0x505,HtcCallbackSample(1,10,bytes(200),convergence))))
        self.assertEqual(runtime.latest_convergence,convergence)
        runtime.close();self.assertIsNone(runtime.latest_convergence)

    def test_calibration_needed_follows_measurements_before_image_arrival(self):
        from sranipal_linux.frames import Verbose
        runtime=EyeRuntime(Session(),association='latest-image',pipeline=object(),publisher=lambda _:None)
        with self.assertRaises(RuntimeError):runtime.is_user_calibration_needed()
        gaze=Verbose();gaze.left.pupil_position.y=.5
        runtime.consume(packet(0x505,HtcCallbackSample(1,10,bytes(gaze))))
        self.assertFalse(runtime.is_user_calibration_needed())
        gaze.left.pupil_position.y=0
        runtime.consume(packet(0x505,HtcCallbackSample(2,11,bytes(gaze))))
        self.assertTrue(runtime.is_user_calibration_needed())
        runtime.close()
        with self.assertRaises(RuntimeError):runtime.is_user_calibration_needed()

    def test_calibration_measurement_freshness_expires_and_recovers(self):
        now=[10.]
        runtime=EyeRuntime(Session(),association='latest-image',pipeline=object(),publisher=lambda _:None,
                           max_measurement_age=.5,arrival_clock=lambda:now[0])
        with self.assertRaises(RuntimeError):runtime.is_user_calibration_needed()
        runtime.consume(packet(0x505,sample(1)))
        now[0]=10.5;self.assertTrue(runtime.is_user_calibration_needed())
        now[0]=10.501
        with self.assertRaisesRegex(RuntimeError,'stale'):runtime.is_user_calibration_needed()
        runtime.consume(packet(0x505,sample(2)))
        self.assertTrue(runtime.is_user_calibration_needed())
        now[0]=10.
        with self.assertRaisesRegex(RuntimeError,'age is unknown'):runtime.is_user_calibration_needed()
        now[0]=float('nan')
        with self.assertRaisesRegex(RuntimeError,'age is unknown'):runtime.is_user_calibration_needed()
        runtime.close()

    def test_measurement_freshness_rejects_invalid_limits(self):
        for value in (0,-1,True,float('inf'),float('nan'),'1'):
            with self.subTest(value=value),self.assertRaises(ValueError):
                EyeRuntime(Session(),association='latest-image',pipeline=object(),max_measurement_age=value)

    def test_gaze_filter_reaches_output_with_explicit_clock(self):
        from sranipal_linux.frames import Verbose
        from sranipal_linux.gaze_filter import GazeSmoother
        class Pipeline:
            def process(self,image,measurement,**kwargs):return measurement
        smoother=GazeSmoother();smoother.set_sensitivity(.007)
        clock=iter((1.,1.01));session=Session();published=[]
        runtime=EyeRuntime(session,association='latest-image',pipeline=Pipeline(),publisher=published.append,
                           gaze_smoother=smoother,gaze_clock=lambda:next(clock))
        runtime.consume(packet(0x508,pair(1)))
        verbose=Verbose();verbose.left.origin_mm.x=1;verbose.left.openness=.75
        runtime.consume(packet(0x505,HtcCallbackSample(1,10,bytes(verbose))))
        verbose.left.origin_mm.x=3
        runtime.consume(packet(0x505,HtcCallbackSample(2,11,bytes(verbose))))
        self.assertTrue(1<published[1].verbose.left.origin_mm.x<3)
        self.assertEqual(published[1].verbose.left.openness,.75)
        self.assertEqual((published[1].source_frame,published[1].source_timestamp_div1000),(2,11))
        runtime.close()
        with self.assertRaises(ValueError):EyeRuntime(Session(),association='latest-image',gaze_smoother=smoother)

    def test_htc_buffer_publishes_measurement_before_first_image(self):
        outputs=[]
        runtime=EyeRuntime(Session(),association='htc-buffer',publish_eye_image=True,
                           publisher=lambda frame,eye_aux:outputs.append((frame,eye_aux)))
        runtime.consume(packet(0x505,sample(9,31)))
        self.assertEqual((outputs[0][0].frame_sequence,outputs[0][0].timestamp),(9,31))
        self.assertEqual(outputs[0][1][224:20224],bytes(20000))
        self.assertEqual(runtime.last_publication['images'],[])
        self.assertEqual(runtime.last_image_update_ns,[None,None])
        captured=LimitedPair(LimitedImage(0,11,0,b'1'*10000),LimitedImage(1,12,0,b'2'*10000))
        self.assertIsNone(runtime.consume(packet(0x508,captured)))
        for number in (13,14):
            with patch('sranipal_linux.eye_runtime.time.monotonic_ns', return_value=number):
                runtime.consume(packet(0x505,sample(number)))
            self.assertEqual(runtime.last_image_update_ns,[13,13])
            self.assertEqual(outputs[-1][1][224:20224],captured.packed().tobytes())
            self.assertEqual([v['source_frame'] for v in runtime.last_publication['images']],[11,12])
        self.assertEqual(len(outputs),3)
        self.assertEqual(runtime.image_publications, {'zero_buffer':1,'changed_pair':1,'repeated_pair':1})
        self.assertEqual(runtime.image_updates_by_eye, [1,1])
        changed = LimitedPair(captured.first, LimitedImage(1,13,1,b'3'*10000))
        runtime.consume(packet(0x508,changed))
        with patch('sranipal_linux.eye_runtime.time.monotonic_ns', return_value=15):
            runtime.consume(packet(0x505,sample(15)))
        self.assertEqual(runtime.last_image_update_ns,[13,15])
        self.assertEqual(runtime.image_updates_by_eye,[1,2])
        self.assertEqual(runtime.image_publications['changed_pair'],2)
        self.assertEqual(runtime.pixel_changes_by_eye,[0,1])
        # Metadata and pixels can change independently, including at identical timestamps.
        renamed = LimitedPair(LimitedImage(0,17,9,captured.first.pixels), LimitedImage(1,13,1,b'4'*10000))
        runtime.consume(packet(0x508,renamed))
        runtime.consume(packet(0x505,sample(16)))
        self.assertEqual(runtime.image_updates_by_eye,[2,2])
        self.assertEqual(runtime.pixel_changes_by_eye,[0,2])
        runtime.close()

    def test_latest_image_policy_uses_latest_pair_without_frame_id_equivalence(self):
        class Pipeline:
            def __init__(self):self.inputs=[]
            def process(self,image,measurement,**kwargs):
                self.inputs.append((image.copy(),kwargs));return kwargs
        session=Session();pipeline=Pipeline();published=[]
        runtime=EyeRuntime(session,association='latest-image',pipeline=pipeline,publisher=published.append)
        self.assertIsNone(runtime.consume(packet(0x505,sample(9))))
        first=pair(10,11);runtime.consume(packet(0x508,first))
        self.assertEqual(runtime.consume(packet(0x505,sample(20))),{'frame_sequence':20,'timestamp_ms':10})
        replacement=LimitedPair(LimitedImage(0,30,0,bytes([3])*10000),LimitedImage(1,31,0,bytes([4])*10000))
        runtime.consume(packet(0x508,replacement))
        runtime.consume(packet(0x505,sample(21)))
        self.assertEqual((pipeline.inputs[-1][0][0,0],pipeline.inputs[-1][0][0,100]),(3,4))
        self.assertEqual(len(published),2);self.assertEqual(runtime.mismatched_image_pairs,0)
        self.assertEqual(runtime.last_publication['frame_sequence'],21)
        self.assertEqual([i['source_frame'] for i in runtime.last_publication['images']],[30,31])
        self.assertIsNone(runtime.last_publication['wearable_adjusted_timestamp'])
        runtime.close();self.assertIsNone(runtime.latest_image)

    def test_latest_image_expiry_stops_republishing_until_new_pair(self):
        class Pipeline:
            def process(self,image,measurement,**kwargs):return kwargs
        now=[10.];published=[]
        runtime=EyeRuntime(Session(),association='latest-image',pipeline=Pipeline(),publisher=published.append,
                           max_image_age=.5,arrival_clock=lambda:now[0])
        runtime.consume(packet(0x508,pair(1)))
        now[0]=10.5;self.assertIsNotNone(runtime.consume(packet(0x505,sample(1))))
        now[0]=10.501;self.assertIsNone(runtime.consume(packet(0x505,sample(2))))
        self.assertEqual(runtime.expired_image_samples,1);self.assertEqual(len(published),1)
        runtime.consume(packet(0x508,pair(2)))
        self.assertIsNotNone(runtime.consume(packet(0x505,sample(3))))
        runtime.close();self.assertIsNone(runtime.latest_image_arrival)

    def test_image_age_rejects_invalid_configuration_and_backward_clock(self):
        for value in (0,-1,True,float('inf'),float('nan')):
            with self.subTest(value=value),self.assertRaises(ValueError):
                EyeRuntime(Session(),association='latest-image',pipeline=object(),max_image_age=value)
        with self.assertRaises(ValueError):
            EyeRuntime(Session(),association='matching-frame-id',pipeline=object(),max_image_age=1)
        now=[1.];runtime=EyeRuntime(Session(),association='latest-image',pipeline=object(),
                                    max_image_age=1,arrival_clock=lambda:now[0])
        runtime.consume(packet(0x508,pair(1)));now[0]=0.
        self.assertIsNone(runtime.consume(packet(0x505,sample(1))))
        self.assertEqual(runtime.expired_image_samples,1)
        runtime.close()

    def test_pair_age_uses_older_eye_arrival_not_pair_completion(self):
        class Pipeline:
            def process(self,image,measurement,**kwargs):return kwargs
        now=[10.4];p=pair(2)
        timed=LimitedPair(p.first,p.second,arrival_times=(10.,10.4))
        runtime=EyeRuntime(Session(),association='latest-image',pipeline=Pipeline(),publisher=lambda _:None,
                           max_image_age=.5,arrival_clock=lambda:now[0])
        runtime.consume(packet(0x508,timed));now[0]=10.51
        self.assertIsNone(runtime.consume(packet(0x505,sample(1))))
        self.assertEqual(runtime.expired_image_samples,1)
        runtime.close()

    def test_latest_pair_expires_when_clock_falls_between_eye_arrivals(self):
        now = [10.4]
        runtime = EyeRuntime(Session(),association='latest-image',pipeline=object(),
                             max_image_age=.5,arrival_clock=lambda:now[0])
        p = pair(2)
        for arrivals in ((10.,10.4), (10.4,10.)):
            now[0] = 10.4
            runtime.consume(packet(0x508, LimitedPair(p.first,p.second,arrival_times=arrivals)))
            now[0] = 10.2
            self.assertIsNone(runtime.consume(packet(0x505,sample(1))))
        self.assertEqual(runtime.expired_image_samples,2)
        self.assertEqual(runtime.frames_published,0)
        runtime.close()

    def test_source_format_events_pass_through_session_and_model(self):
        from sranipal_linux.eye_session import EyeSession,SessionState
        from sranipal_linux.tobii_link import UsbServiceMessage
        from sranipal_linux.tobii_protocol import ServiceMessage,decode_service_message
        from test_readout import wearable_message
        class Link:
            def close(self):pass
        def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
        def uint(n):return typed(2,struct.pack('>I',n))
        def desc(n):return typed(5,struct.pack('>I',n))
        def blob(data):return typed(0x15,struct.pack('>I',len(data))+data)
        def fields_packet(fields):
            return desc((len(fields)<<16)|0xbb8)+b''.join(desc(0x20bb9)+uint(k)+v for k,v in fields)
        def image(eye):
            region=desc(0x20100)+uint(0)+desc(0x932c8)+uint(eye)+typed(3,struct.pack('>i',0))*2+uint(0)*2+uint(200)*3+uint(0)
            fields=((1,typed(6,struct.pack('>Q',123))),(2,uint(8)),(4,uint(100)),(8,region),(15,blob(bytes(40000))))
            return UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x508,0,fields_packet(fields)))
        payload=bytearray(decode_service_message(wearable_message()).payload)
        struct.pack_into('>I',payload,5,(25<<16)|0xbb8)
        vec=desc(0x31f42)+typed(3,struct.pack('>i',65536))*3
        for identity in (14,15,18,19,20,21,26,27):
            payload+=desc(0x20bb9)+uint(identity)+(vec if identity in (18,20) else uint(100 if identity==15 else 1))
        payload+=desc(0x20bb9)+uint(28)+uint(1)
        payload+=desc(0x20bb9)+uint(29)+typed(3,struct.pack('>i',2*65536))
        wearable=UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x505,0,bytes(payload)))
        session=EyeSession(Link(),response_profile='platform-service',streams=(0x508,0x505))
        session.state=SessionState.STREAMING;session.subscribed=[0x508,0x505]
        session.time_sync.update(10000,10100,9000)
        frames=[];runtime=EyeRuntime(session,association='matching-frame-id',publisher=frames.append)
        self.assertIsNone(runtime.consume(image(0)))
        self.assertIsNone(runtime.consume(wearable))
        frame=runtime.consume(image(1))
        self.assertEqual((frame.frame_sequence,frame.timestamp),(100,123457))
        self.assertEqual(frame.verbose.left.origin_mm.x,1.)
        self.assertEqual((runtime.latest_convergence.valid,runtime.latest_convergence.value),(True,2.))
        self.assertFalse(frame.verbose.combined.convergence_valid)
        self.assertEqual(len(frames),1)
        runtime.close()

    def test_partial_wearable_reaches_pipeline_with_missing_fields_invalid(self):
        from sranipal_linux.eye_session import EyeSession,SessionState
        from sranipal_linux.tobii_link import UsbServiceMessage
        from sranipal_linux.tobii_protocol import ServiceMessage
        class Link:
            def close(self):pass
        class Pipeline:
            def process(self,image,measurement,**kwargs):return measurement.verbose
        def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
        def uint(n):return typed(2,struct.pack('>I',n))
        def desc(n):return typed(5,struct.pack('>I',n))
        values=((1,typed(6,struct.pack('>Q',12345))),(14,uint(0)),(15,uint(7)),
                (2,desc(0x31f42)+typed(3,struct.pack('>i',65536))*3),(3,uint(1)))
        body=desc((len(values)<<16)|0xbb8)+b''.join(desc(0x20bb9)+uint(k)+v for k,v in values)
        session=EyeSession(Link(),response_profile='platform-service',streams=(0x505,),allow_partial_measurements=True)
        session.state=SessionState.STREAMING;session.subscribed=[0x505];session.time_sync.update(10000,10100,9000)
        wearable=UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x505,0,body))
        class PartialSession:
            decode_timed_htc_sample=session.decode_timed_htc_sample
            def decode_limited_pair(self,packet):return packet.value
            def close(self):session.close()
        published=[];runtime=EyeRuntime(PartialSession(),association='latest-image',pipeline=Pipeline(),publisher=published.append)
        runtime.consume(packet(0x508,pair(7)))
        result=runtime.consume(wearable)
        self.assertEqual(result.left.validity,1);self.assertEqual(result.right.validity,0)
        self.assertEqual(result.combined.eye.validity,0);self.assertEqual(result.left.origin_mm.x,1.)
        self.assertIs(runtime.last_publication['tracking_improvement_fields_complete'],False)
        with self.assertRaisesRegex(RuntimeError,'calibration status is unknown'):
            runtime.is_user_calibration_needed()
        self.assertEqual(len(published),1);runtime.close()

    def test_partial_calibration_heuristic_uses_only_supplied_positions(self):
        from sranipal_linux.frames import Verbose
        runtime=EyeRuntime(Session(),association='latest-image',pipeline=object(),publisher=lambda _:None)
        self.addCleanup(runtime.close)
        for ids, left, right, expected in (
            ((), .5, .5, None), ((16,), .5, 0., False), ((17,), 0., .5, False),
            ((16,), .35, .5, None), ((17,), .5, .65, None),
            ((16,17), .35, .65, True), ((16,17), .35, .5, False)
        ):
            with self.subTest(ids=ids, left=left, right=right):
                verbose=Verbose()
                verbose.left.pupil_position.y=left
                verbose.right.pupil_position.y=right
                runtime.consume(packet(0x505,HtcCallbackSample(1,10,bytes(verbose),source_fields=frozenset(ids))))
                if expected is None:
                    with self.assertRaises(RuntimeError):runtime.is_user_calibration_needed()
                else:
                    self.assertIs(runtime.is_user_calibration_needed(),expected)

    def test_out_of_order_matching_bounded_storage_and_no_duplicate_publication(self):
        class Pipeline:
            def __init__(self):self.calls=[]
            def process(self,image,measurement,**kwargs):
                self.calls.append((image.shape,measurement,kwargs));return kwargs
        pipeline=Pipeline();session=Session();published=[]
        runtime=EyeRuntime(session,association='matching-frame-id',pipeline=pipeline,publisher=published.append,max_pending=2)
        self.assertIsNone(runtime.consume(packet(0x508,pair(2,3))))
        self.assertEqual(runtime.mismatched_image_pairs,1)
        for n in (1,2,3):runtime.consume(packet(0x505,sample(n)))
        self.assertEqual(list(runtime.measurements),[2,3])
        self.assertIsNone(runtime.consume(packet(0x508,pair(1))))
        result=runtime.consume(packet(0x508,pair(3)))
        self.assertEqual(result,{'frame_sequence':3,'timestamp_ms':10})
        self.assertEqual(len(published),1)
        self.assertIsNone(runtime.consume(packet(0x505,sample(3))))
        self.assertIsNone(runtime.consume(packet(0x508,pair(3))))
        self.assertEqual(len(published),1)
        runtime.close();self.assertTrue(session.closed)

    def test_matching_age_expires_stale_inputs_and_completed_ids(self):
        class Pipeline:
            def process(self,image,measurement,**kwargs):return kwargs
        now=[10.];published=[]
        runtime=EyeRuntime(Session(),association='matching-frame-id',pipeline=Pipeline(),publisher=published.append,
                           max_match_age=.5,arrival_clock=lambda:now[0])
        runtime.consume(packet(0x505,sample(7)));now[0]=10.5
        self.assertIsNotNone(runtime.consume(packet(0x508,pair(7))))
        now[0]=10.6;runtime.consume(packet(0x505,sample(8)))
        now[0]=11.101;self.assertIsNone(runtime.consume(packet(0x508,pair(8))))
        self.assertEqual(runtime.expired_match_samples,1)
        # Once the old completed entry expires, a reused sequence can complete.
        runtime.consume(packet(0x508,pair(7)))
        self.assertIsNotNone(runtime.consume(packet(0x505,sample(7))))
        self.assertEqual(len(published),2);runtime.close()

    def test_matching_age_checks_both_eyes_after_decode_and_at_publication(self):
        now = [10.]
        class TimedSession(Session):
            def decode_limited_pair(self, packet):
                now[0] = 10.4
                return super().decode_limited_pair(packet)
        class Pipeline:
            def process(self, image, measurement, **kwargs):
                return kwargs
        for arrivals in ((10., 10.4), (10.4, 10.)):
            for measurement_time, expected in ((10.2, False), (10.45, True), (10.51, False)):
                with self.subTest(arrivals=arrivals, measurement_time=measurement_time):
                    now[0] = 10.
                    runtime = EyeRuntime(TimedSession(), association='matching-frame-id', pipeline=Pipeline(),
                                         publisher=lambda _: None, max_match_age=.5, arrival_clock=lambda: now[0])
                    p = pair(2)
                    runtime.consume(packet(0x508, LimitedPair(p.first,p.second,arrival_times=arrivals)))
                    self.assertIn(2, runtime.images)
                    now[0] = measurement_time
                    result = runtime.consume(packet(0x505, sample(2)))
                    self.assertEqual(result is not None, expected)
                    self.assertEqual(runtime.expired_match_samples, int(not expected))
                    runtime.close()

    def test_matching_age_rejects_old_eye_and_backward_time(self):
        now=[1.];runtime=EyeRuntime(Session(),association='matching-frame-id',pipeline=object(),
                                    publisher=lambda _:None,max_match_age=.5,arrival_clock=lambda:now[0])
        p=pair(1);old=LimitedPair(p.first,p.second,arrival_times=(.4,1.))
        self.assertIsNone(runtime.consume(packet(0x508,old)))
        self.assertEqual(runtime.expired_match_samples,1)
        runtime.consume(packet(0x505,sample(2)));now[0]=.9
        self.assertIsNone(runtime.consume(packet(0x508,pair(2))))
        self.assertEqual(runtime.expired_match_samples,2);runtime.close()
        for limit in (0,True,float('nan'),float('inf')):
            with self.assertRaises(ValueError):EyeRuntime(Session(),association='matching-frame-id',max_match_age=limit)
        with self.assertRaises(ValueError):EyeRuntime(Session(),association='latest-image',max_match_age=1)

    def test_real_model_pipeline_publishes_sdk_frame_and_preserves_wrapped_sequence(self):
        session=Session();frames=[]
        runtime=EyeRuntime(session,association='matching-frame-id',publisher=frames.append)
        session.events=[packet(0x508,pair(0xffffffff)),packet(0x505,sample(0xffffffff,321))]
        result=runtime.step(1)
        self.assertEqual(len(result),1)
        self.assertEqual((result[0].frame_sequence,result[0].timestamp),(-1,321))
        self.assertEqual(bytes(result[0]),bytes(frames[0]))
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if library:
            native=C.CDLL(library);native.Initial.argtypes=[C.c_int32,C.c_void_p]
            native.GetEyeData_v2.argtypes=[C.POINTER(EyeDataV2)]
            with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
                publish(result[0]);self.assertEqual(native.Initial(2,None),0)
                try:
                    received=EyeDataV2();self.assertEqual(native.GetEyeData_v2(C.byref(received)),0)
                    self.assertEqual(bytes(received),bytes(result[0]))
                finally:native.Release(2)
        runtime.close()

    def test_error_closes_session_and_clears_pending(self):
        session=Session()
        def reject(_):raise OSError('write failed')
        runtime=EyeRuntime(session,association='matching-frame-id',publisher=reject)
        runtime.consume(packet(0x505,sample(1)))
        with self.assertRaises(OSError):runtime.consume(packet(0x508,pair(1)))
        self.assertEqual(runtime.state,EyeRuntimeState.FAILED)
        self.assertIsNone(runtime.last_publication)
        self.assertTrue(session.closed);self.assertFalse(runtime.measurements)
        with self.assertRaises(RuntimeError):runtime.step(1)
        runtime.close();runtime.close()

    def test_association_must_be_explicit(self):
        with self.assertRaises(ValueError):EyeRuntime(Session(),association='assume-synchronized')
