import ctypes as C
import os
import tempfile
import threading
import time
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch
from sranipal_linux.frames import EyeDataV2, publish
from sranipal_linux.eye_service import EyeService
from test_eye_service import FakeSession,Pipeline

class TimeSyncAPITests(unittest.TestCase):
    def initialize_standalone_eye(self, native):
        publish(EyeDataV2())
        self.assertEqual(native.Initial(2, None), 0)
        self.addCleanup(native.Release, 2)

    def test_slow_requested_samples_leave_a_poll_between_attempts(self):
        from concurrent.futures import ThreadPoolExecutor
        from test_eye_runtime import sample, packet
        now = [0.]
        session = FakeSession()
        service = EyeService(session, clock_method='ctrl1', sync_interval=100, pipeline=Pipeline(),
                             publisher=lambda _:None, clock=lambda:now[0], clock_ns=lambda:0)
        self.addCleanup(service.close)
        service.start()
        service.step(1.)
        service.timesync_attempt_limit = 3
        order = []
        original_poll = session.poll
        def poll(deadline):
            order.append('poll')
            return original_poll(deadline)
        def slow_sample(deadline, *, clock_ns):
            now[0] = deadline
            order.append('sample')
            return False
        session.synchronize_ctrl1_clock = slow_sample
        session.poll = poll
        with ThreadPoolExecutor(1) as executor:
            request = executor.submit(service.timesync_requests.request)
            self.assertTrue(service.timesync_requests.requested.wait(.25))
            for _ in range(2):
                self.assertEqual(service.step(now[0]+.01), ())
                session.events = [packet(0x505,sample(1))]
                self.assertEqual(len(service.step(now[0]+.01)), 1)
            service.step(now[0]+.01)
            self.assertFalse(request.result(timeout=1))
        self.assertEqual(order, ['sample','poll','sample','poll','sample'])

    def test_opt_in_retry_pumps_events_and_stops_at_success_or_limit(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.SRanipal_UpdateTimeSync.restype=C.c_int32
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            self.initialize_standalone_eye(native)
            session=FakeSession();service=EyeService(session,clock_method='ctrl1',association='matching-frame-id',
                sync_interval=100,pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:0.,clock_ns=lambda:0)
            server=service.enable_timesync_api(directory=directory,attempt_limit=3)
            try:
                service.start();service.step(10)
                for succeed,expected in ((True,0),(False,-1)):
                    result=[];session.accept=False
                    caller=threading.Thread(target=lambda:result.append(native.SRanipal_UpdateTimeSync()))
                    caller.start();self.assertTrue(server.requested.wait(.25))
                    before=session.calls.count('poll')
                    service.step(10);service.step(10)
                    self.assertEqual(result,[])
                    session.accept=succeed;service.step(10);caller.join(1)
                    self.assertEqual(result,[expected])
                    self.assertEqual(session.calls.count('poll')-before,3)
                    self.assertIsNone(service._timesync_pending)
            finally:service.close()

    def test_retry_is_abandoned_after_client_timeout(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.SRanipal_UpdateTimeSync.restype=C.c_int32
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            self.initialize_standalone_eye(native)
            session=FakeSession();service=EyeService(session,clock_method='ctrl1',association='matching-frame-id',
                sync_interval=100,pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:0.,clock_ns=lambda:0)
            server=service.enable_timesync_api(directory=directory,attempt_limit=999)
            try:
                service.start();service.step(10);session.accept=False;result=[]
                caller=threading.Thread(target=lambda:result.append(native.SRanipal_UpdateTimeSync()))
                caller.start();self.assertTrue(server.requested.wait(.25));service.step(10)
                caller.join(1);self.assertEqual(result,[13])
                count=session.calls.count('sync-ctrl1');service.step(10)
                self.assertEqual(session.calls.count('sync-ctrl1'),count)
                self.assertIsNone(service._timesync_pending)
            finally:service.close()

    def test_native_request_forces_sample_and_reports_result(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.SRanipal_UpdateTimeSync.argtypes=[];native.SRanipal_UpdateTimeSync.restype=C.c_int32
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            self.initialize_standalone_eye(native)
            session=FakeSession();service=EyeService(session,clock_method='ctrl1',association='matching-frame-id',
                sync_interval=100,pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:0.,clock_ns=lambda:0)
            server=service.enable_timesync_api(directory=directory)
            try:
                service.start();service.step(10)
                self.assertEqual(session.calls.count('sync-ctrl1'),1)
                for accepted,expected in ((True,0),(False,-1)):
                    session.accept=accepted;result=[]
                    caller=threading.Thread(target=lambda:result.append(native.SRanipal_UpdateTimeSync()))
                    caller.start()
                    self.assertTrue(server.requested.wait(.25))
                    service.step(10);caller.join(1)
                    self.assertFalse(caller.is_alive());self.assertEqual(result,[expected])
                self.assertEqual(session.calls.count('sync-ctrl1'),3)
                self.assertEqual(service.rejected_sync_samples,1)
            finally:service.close()
            self.assertEqual(native.SRanipal_UpdateTimeSync(),13)
            self.assertEqual(native.Release(2), 0)
            self.assertEqual(native.SRanipal_UpdateTimeSync(), -2)

    def test_timed_out_request_is_not_completed_by_later_sample(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library);native.SRanipal_UpdateTimeSync.argtypes=[];native.SRanipal_UpdateTimeSync.restype=C.c_int32
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            self.initialize_standalone_eye(native)
            session=FakeSession();service=EyeService(session,clock_method='ctrl1',association='matching-frame-id',
                sync_interval=100,pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:0.,clock_ns=lambda:0)
            server=service.enable_timesync_api(directory=directory)
            try:
                service.start();service.step(10)
                self.assertEqual(native.SRanipal_UpdateTimeSync(),13)
                self.assertFalse(server.requested.is_set())
                service.step(10)
                self.assertEqual(session.calls.count('sync-ctrl1'),1)
            finally:service.close()

    def test_hosted_update_uses_service_thread_without_unix_socket(self):
        from concurrent.futures import ThreadPoolExecutor
        from sranipal_linux.runtime_host import RuntimeHost

        library = os.environ.get("SRANIPAL_TEST_LIBRARY")
        if not library:
            self.skipTest("native SDK test library not selected")
        native = C.CDLL(library)
        session = FakeSession()
        service = EyeService(session, clock_method="ctrl1", association="matching-frame-id",
                             sync_interval=100, pipeline=Pipeline(), publisher=lambda _: None,
                             clock=lambda: 0., clock_ns=lambda: 0)
        self.addCleanup(service.close)
        service.start()
        service.step(10)
        host = RuntimeHost(service)
        master, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(native.SRanipalLinux_DestroyRuntimeConnection)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(master), SRANIPAL_LINUX_EYE_ENABLED="1"):
            self.assertEqual(native.Initial(0, None), 0)
            self.addCleanup(native.Release, 0)
            self.assertIsNone(service.timesync_server)
            with ThreadPoolExecutor(max_workers=1) as caller:
                for accepted, status in ((False, -1), (True, 0)):
                    session.accept = accepted
                    future = caller.submit(native.SRanipal_UpdateTimeSync)
                    self.assertTrue(service.timesync_requests.requested.wait(.25))
                    self.assertFalse(service.timesync_requests.request())
                    service.step(10)
                    self.assertEqual(future.result(timeout=1), status)
                future = caller.submit(native.SRanipal_UpdateTimeSync)
                self.assertTrue(service.timesync_requests.requested.wait(.25))
                service.close()
                self.assertEqual(future.result(timeout=1), 13)
        self.assertEqual(session.calls.count('sync-ctrl1'), 3)
