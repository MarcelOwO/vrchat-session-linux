import struct
import tempfile
import unittest
import os
import threading
from unittest.mock import patch
from types import SimpleNamespace
from sranipal_linux.eye_device_control import EyeDeviceControlServer,request_control
from sranipal_linux.eye_session import EyeSession,SessionState
from sranipal_linux.eye_service import EyeService,EyeServiceState
from test_eye_session import Link
from test_eye_service import Pipeline
from test_tracker_state import field

def empty():return SimpleNamespace(responses=(),expired_requests=(),events=())
class QueryLink(Link):
    def __init__(self):super().__init__();self.batch=empty()
    def poll(self,deadline):
        batch=self.batch;self.batch=empty();return batch

class DeviceControlTests(unittest.TestCase):
    def test_tracker_state_query_preserves_unknowns_and_does_not_reconcile_calibration(self):
        from sranipal_linux.calibration import CalibrationState
        with tempfile.TemporaryDirectory() as directory:
            session=self.session();session.calibration.state=CalibrationState.UNCERTAIN
            server=EyeDeviceControlServer(session,directory=directory).start()
            try:
                token=request_control({'action':'query','property':'tracker_state'},directory=directory)['request_id']
                server.advance();self.assertEqual(session.link.commands[-1].opcode,1490)
                body=field(1,'true')+field(1,'false')+field(8,'true')+field(7,'077')
                session.link.batch=SimpleNamespace(responses=((None,session.link.reply(body)),),expired_requests=(),events=())
                session.poll(1);server.advance()
                result=request_control({'action':'result','request_id':token},directory=directory)
                self.assertEqual(result['outcome'],'complete')
                self.assertEqual(result['value'],{'power_save_active':False,'device_paused':None,'calibration_active':True,'field7':63})
                self.assertEqual(session.calibration.state,CalibrationState.UNCERTAIN)
                self.assertIsNone(session.device_calibration_active)
                server.advance();self.assertEqual(len(session.link.commands),1)
            finally:server.close();session.close()

    def test_tracker_state_timeout_malformed_and_replaced_results(self):
        session=self.session();server=EyeDeviceControlServer(session)
        try:
            token=server.submit('query','tracker_state')['request_id'];server.advance()
            session.link.batch=SimpleNamespace(responses=(),expired_requests=(session.link.commands[-1],),events=())
            session.poll(1);server.advance()
            self.assertEqual(server.result(token)['outcome'],'failed')
            self.assertIn('timed out',server.result(token)['error'])
            for body in (field(1,'unknown'),field(8,'unknown')):
                token=server.submit('query','tracker_state')['request_id'];server.advance()
                session.link.batch=SimpleNamespace(responses=((None,session.link.reply(body)),),expired_requests=(),events=())
                session.poll(1);server.advance()
                self.assertEqual(server.result(token)['outcome'],'failed')
                self.assertEqual(session.state,SessionState.STREAMING)
            token=server.submit('query','tracker_state')['request_id'];server.advance()
            session.link.batch=SimpleNamespace(responses=((None,session.link.reply()),),expired_requests=(),events=())
            session.poll(1);session.query_tracker_state();server.advance()
            self.assertEqual(server.result(token)['outcome'],'uncertain')
        finally:server.close();session.close()

    def test_pending_write_does_not_block_socket_results_or_close(self):
        with tempfile.TemporaryDirectory() as directory:
            session=self.session();entered=threading.Event();release=threading.Event()
            original=session.link.request
            def slow(builder):
                entered.set()
                if not release.wait(2):raise OSError('simulated submission timeout')
                return original(builder)
            session.link.request=slow
            server=EyeDeviceControlServer(session,directory=directory).start()
            token=server.submit('set','enabled_eye',2)['request_id']
            owner=threading.Thread(target=server.advance);owner.start()
            try:
                self.assertTrue(entered.wait(.5))
                result=request_control({'action':'result','request_id':token},directory=directory)
                self.assertEqual(result['outcome'],'pending')
                busy=request_control({'action':'set','property':'enabled_eye','value':1},directory=directory)
                self.assertEqual(busy['outcome'],'rejected')
                server.close();self.assertEqual(server.result(token)['outcome'],'uncertain')
                with self.assertRaises(RuntimeError):server.reopen()
            finally:
                release.set();owner.join(2);server.close()
            self.assertFalse(owner.is_alive())
            self.assertEqual(len(session.link.commands),1)
            self.assertEqual(server.result(token)['outcome'],'uncertain')
            session.close()
    def test_startup_queue_waits_until_session_is_streaming(self):
        with tempfile.TemporaryDirectory() as directory:
            session=EyeSession(QueryLink(),response_profile='platform-service')
            service=EyeService(session,clock_method='ctrl1',association='matching-frame-id',sync_interval=5,
                               pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:0.,clock_ns=lambda:0)
            server=service.enable_device_control_api(directory=directory)
            token=server.submit('query','enabled_eye')['request_id']
            try:
                service.start();service.step(10)
                self.assertEqual([command.opcode for command in session.link.commands],[1000])
                self.assertEqual(server.result(token)['outcome'],'queued')
            finally:service.close()
            self.assertEqual(server.result(token)['outcome'],'cancelled')

    def test_lost_submission_reply_is_uncertain_and_sent_once(self):
        with patch('sranipal_linux.eye_device_control.socket.socket') as factory:
            client=factory.return_value.__enter__.return_value
            client.getsockopt.return_value=struct.pack('3i',1,os.getuid(),1)
            client.recv.return_value=b''
            with self.assertRaisesRegex(RuntimeError,'unknown'):
                request_control({'action':'set','property':'enabled_eye','value':2},directory='/tmp')
            self.assertEqual(client.sendall.call_count,1)
    def session(self):
        session=EyeSession(QueryLink(),response_profile='platform-service');session.state=SessionState.STREAMING
        return session

    def test_service_socket_submission_runs_only_on_owner_and_returns_correlated_result(self):
        with tempfile.TemporaryDirectory() as directory:
            session=self.session();session.time_sync.offset=0
            session.synchronize_ctrl1_clock=lambda deadline,clock_ns:True
            service=EyeService(session,clock_method='ctrl1',association='matching-frame-id',sync_interval=5,
                               pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:0.,clock_ns=lambda:0)
            service.state=EyeServiceState.STREAMING
            server=service.enable_device_control_api(directory=directory)
            try:
                queued=request_control({'action':'query','property':'output_frequency'},directory=directory)
                self.assertEqual(queued['outcome'],'queued');self.assertEqual(session.link.commands,[])
                with self.assertRaises(RuntimeError):service.stop()
                service.step(10);self.assertEqual(len(session.link.commands),1)
                session.link.batch=SimpleNamespace(responses=((None,session.link.reply(b'\x03'+struct.pack('>Ii',4,90*65536))),),expired_requests=(),events=())
                service.step(10)
                result=request_control({'action':'result','request_id':queued['request_id']},directory=directory)
                self.assertEqual((result['outcome'],result['value']),('complete',90.))
            finally:service.close()
            self.assertFalse(server.path.exists())

    def test_update_is_acknowledged_separately_and_never_replayed(self):
        session=self.session();server=EyeDeviceControlServer(session)
        result=server.submit('set','enabled_eye',2);token=result['request_id']
        server.advance();self.assertEqual(len(session.link.commands),1)
        self.assertEqual(server.result(token)['outcome'],'pending')
        session.link.batch=SimpleNamespace(responses=((None,session.link.reply()),),expired_requests=(),events=())
        session.poll(1);server.advance()
        self.assertEqual(server.result(token)['outcome'],'acknowledged')
        self.assertNotIn('enabled_eye',session.device_properties)
        for _ in range(3):server.advance();server.result(token)
        self.assertEqual(len(session.link.commands),1)
        session.close();server.close()

    def test_timeout_replaced_result_and_close_have_explicit_outcomes(self):
        session=self.session();server=EyeDeviceControlServer(session)
        token=server.submit('query','enabled_eye')['request_id'];server.advance()
        session.link.batch=SimpleNamespace(responses=(),expired_requests=(session.link.commands[-1],),events=())
        session.poll(1);server.advance();self.assertEqual(server.result(token)['outcome'],'failed')
        token=server.submit('query','enabled_eye')['request_id'];server.advance()
        session.link.batch=SimpleNamespace(responses=((None,session.link.reply(b'\x02'+struct.pack('>II',4,1))),),expired_requests=(),events=())
        session.poll(1);session.query_device_property('enabled_eye');server.advance()
        self.assertEqual(server.result(token)['outcome'],'uncertain')
        session.close();server.close()
        session=self.session();server=EyeDeviceControlServer(session)
        token=server.submit('set','output_frequency',120.)['request_id'];server.close()
        self.assertEqual(server.result(token)['outcome'],'cancelled');self.assertEqual(session.link.commands,[])
        session.close()

    def test_validation_busy_and_freeze_prevent_unintended_requests(self):
        session=self.session();server=EyeDeviceControlServer(session)
        with self.assertRaises(ValueError):server.submit('set','enabled_eye',0)
        with self.assertRaises(ValueError):server.submit('set','unknown',1)
        server.freeze()
        with self.assertRaises(RuntimeError):server.submit('query','enabled_eye')
        server.reopen();server.submit('query','enabled_eye')
        with self.assertRaises(RuntimeError):server.submit('set','output_frequency',120.)
        with self.assertRaises(RuntimeError):server.freeze()
        self.assertEqual(session.link.commands,[])
        server.close();session.close()
