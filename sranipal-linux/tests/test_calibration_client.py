import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from sranipal_linux.calibration_client import CalibrationClient,CalibrationRejected,CalibrationOutcomeUncertain
from sranipal_linux.calibration_control import CalibrationControl
from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
from sranipal_linux.calibration_server import CalibrationServer,_REQUEST
from test_calibration_dispatcher import Session

class CalibrationClientTests(unittest.TestCase):
    def test_diagnostic_query_through_socket_and_owner_thread(self):
        from types import SimpleNamespace
        from sranipal_linux.eye_session import EyeSession,SessionState
        from sranipal_linux.calibration import CalibrationState
        from sranipal_linux.tobii_protocol import ServiceMessage
        from test_tracker_state import field
        class Link:
            closed=False
            def request(self,builder):
                self.command=builder(1);return self.command
            def poll(self,deadline):return self.batch
            def close(self):self.closed=True
        with tempfile.TemporaryDirectory() as directory:
            link=Link();session=EyeSession(link,response_profile='platform-service');session.state=SessionState.STREAMING
            session.calibration.state=CalibrationState.UNCERTAIN
            dispatcher=CalibrationDispatcher(session)
            with CalibrationServer(CalibrationControl(dispatcher),directory=directory):
                client=CalibrationClient(directory=directory);handle=client.initial()
                client.query_tracker_state(handle)
                self.assertIsNone(client.result(handle))
                dispatcher.advance();self.assertEqual(link.command.opcode,1490)
                with self.assertRaises(CalibrationRejected):client.query_tracker_state(handle)
                reply=ServiceMessage(0x52,1,0,1490,0,field(8,'true'))
                link.batch=SimpleNamespace(responses=((None,reply),),expired_requests=(),events=())
                session.poll(1);dispatcher.advance()
                self.assertEqual(client.result(handle).outcome,'state_active')
                self.assertEqual(session.calibration.state,CalibrationState.UNCERTAIN)
                self.assertIsNone(session.device_calibration_active)
                session.close()

    def test_client_controls_session_and_retains_result(self):
        with tempfile.TemporaryDirectory() as directory:
            session=Session();dispatcher=CalibrationDispatcher(session)
            with CalibrationServer(CalibrationControl(dispatcher),directory=directory):
                client=CalibrationClient(directory=directory)
                handle=client.initial()
                client.send(handle,8)
                self.assertIsNone(client.result(handle))
                dispatcher.advance();session.reply();dispatcher.advance()
                result=client.result(handle)
                self.assertEqual((result.outcome,result.raw_status,result.htc_status),('acknowledged',0,0))
                self.assertEqual(client.result(handle),result)
                with self.assertRaises(CalibrationRejected):client.release(handle)
                client.send(handle,10,(.1,.2,.3))
                dispatcher.advance();session.reply();dispatcher.advance()
                self.assertEqual(client.result(handle).outcome,'acknowledged')
                client.send(handle,12);dispatcher.advance();session.reply();dispatcher.advance()
                client.release(handle)
                with self.assertRaises(CalibrationRejected):client.result(handle)

    def test_all_ones_device_status_is_not_an_absent_status(self):
        with tempfile.TemporaryDirectory() as directory:
            session=Session();dispatcher=CalibrationDispatcher(session)
            with CalibrationServer(CalibrationControl(dispatcher),directory=directory):
                client=CalibrationClient(directory=directory);handle=client.initial()
                client.send(handle,8);dispatcher.advance();session.reply(0xffffffff);dispatcher.advance()
                result=client.result(handle)
                self.assertEqual((result.outcome,result.raw_status,result.htc_status),
                                 ('acknowledged',0xffffffff,1027))
                self.assertEqual(client.result(handle),result)
                self.assertEqual((client.followup(handle).request_id,client.followup(handle).raw_status),
                                 (result.request_id,None))
                client.release(handle)

    def test_stop_restore_followup_status_retains_all_uint32_values(self):
        from sranipal_linux.calibration_restore import CalibrationRestorePlan
        from sranipal_linux.calibration_results import CalibrationArchive
        for status in (0,17,0xffffffff):
            with self.subTest(status=status),tempfile.TemporaryDirectory() as directory:
                session=Session();dispatcher=CalibrationDispatcher(session)
                with CalibrationServer(CalibrationControl(dispatcher),directory=directory):
                    client=CalibrationClient(directory=directory);handle=client.initial()
                    client.send(handle,8);dispatcher.advance();session.reply();dispatcher.advance();client.result(handle)
                    dispatcher.set_stop_restore_plan(CalibrationRestorePlan(1,2,CalibrationArchive('device-1',b'profile')))
                    request=client.send(handle,12);dispatcher.advance();session.reply();dispatcher.advance()
                    self.assertIsNone(client.followup(handle))
                    session.reply(status);dispatcher.advance()
                    result=client.result(handle);followup=client.followup(handle)
                    self.assertEqual((result.request_id,result.raw_status),(request,0))
                    self.assertEqual((followup.request_id,followup.raw_status),(request,status))
                    self.assertEqual(client.result(handle),result)
                    client.release(handle)

    def test_failed_snapshot_preserves_archive_stop_plan_and_handle(self):
        import struct
        from unittest.mock import patch
        from sranipal_linux.calibration import CalibrationState
        from sranipal_linux.calibration_restore import CalibrationRestorePlan
        from sranipal_linux.calibration_results import CalibrationArchive
        from sranipal_linux.eye_session import EyeSession, SessionState
        from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
        from sranipal_linux.tobii_link import ServiceLink, wrap_service_message
        from test_tobii_link import FakeUsb, message

        def blob(data):
            return struct.pack('>BII', 0x15, len(data)+4, len(data)) + data

        for failure in ('timeout', 'malformed'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, patch.dict(
                    os.environ, XDG_STATE_HOME=directory):
                clock = [0.]
                usb = FakeUsb()
                link = ServiceLink(usb, incoming_length_mode='total', outgoing_length_mode='total',
                                   clock=lambda:clock[0], timeout=1.)
                session = EyeSession(link, response_profile='platform-service')
                self.addCleanup(session.close)
                session.state = SessionState.STREAMING
                session.unit_info = {'serial':'test-tracker'}
                session.device_calibration_profile_id = 42
                dispatcher = CalibrationDispatcher(session)
                local = LocalCalibrationProfile.for_device('test-tracker')
                local.path.parent.mkdir(parents=True)
                old = CalibrationArchive('test-tracker', b'original profile', 7)
                old.save(local.path)
                dispatcher.set_stop_restore_plan(CalibrationRestorePlan(42, 7, old))
                def reply(command, payload=b''):
                    raw = message(0x52, command.message_id, command.opcode, body=payload)
                    return wrap_service_message(raw, length_mode='total')

                with CalibrationServer(CalibrationControl(dispatcher), directory=directory):
                    client = CalibrationClient(directory=directory)
                    handle = client.initial()
                    request = client.save_local(handle)
                    dispatcher.advance()
                    failed = session.calibration.pending.command
                    if failure == 'timeout':
                        clock[0] += 2
                    else:
                        usb.reads.append(reply(failed,b'malformed'))
                    session.poll(3.)
                    dispatcher.advance()
                    result = client.inspect_result(handle)
                    self.assertEqual((result.request_id,result.outcome,result.raw_status,result.htc_status),
                                     (request,'rejected',None,None))
                    self.assertIn('timed out' if failure=='timeout' else 'Unusable calibration profile',result.detail)
                    self.assertEqual(local.load(),old)
                    self.assertEqual(session.calibration.state,CalibrationState.IDLE)
                    self.assertEqual(session.state,SessionState.STREAMING)
                    self.assertEqual(len(usb.writes),1)
                    client.release(handle)
                    handle = client.initial()
                    retried = client.save_local(handle)
                    dispatcher.advance()
                    current = session.calibration.pending.command
                    self.assertNotEqual(current.message_id,failed.message_id)
                    usb.reads.append(reply(failed,blob(b'stale')))
                    session.poll(3.)
                    dispatcher.advance()
                    self.assertIsNone(client.result(handle))
                    self.assertEqual(local.load(),old)
                    usb.reads.append(reply(current,blob(b'current')))
                    session.poll(3.)
                    dispatcher.advance()
                    self.assertEqual(client.result(handle).request_id,retried)
                    self.assertEqual(local.load(),CalibrationArchive('test-tracker',b'current',42))
                    for cmd in (8, 12):
                        client.send(handle,cmd)
                        dispatcher.advance()
                        usb.reads.append(reply(session.calibration.pending.command))
                        session.poll(3.)
                        dispatcher.advance()
                        if cmd == 8:
                            self.assertEqual(client.result(handle).htc_status,0)
                    restore = session.calibration.pending.command
                    self.assertEqual((restore.opcode,restore.payload),(1110,blob(old.blob)))
                    usb.reads.append(reply(restore))
                    session.poll(3.)
                    dispatcher.advance()
                    self.assertEqual(client.result(handle).htc_status,0)
                    client.release(handle)

    def test_timed_out_write_late_reply_and_query_require_explicit_reconciliation(self):
        from sranipal_linux.calibration import CalibrationState
        from sranipal_linux.eye_session import EyeSession,SessionState
        from sranipal_linux.tobii_link import ServiceLink,wrap_service_message
        from test_tobii_link import FakeUsb,message
        from test_tracker_state import field
        now=[0.];usb=FakeUsb()
        link=ServiceLink(usb,incoming_length_mode='total',outgoing_length_mode='total',
                         clock=lambda:now[0],timeout=1.)
        session=EyeSession(link,response_profile='platform-service');session.state=SessionState.STREAMING
        dispatcher=CalibrationDispatcher(session)
        with tempfile.TemporaryDirectory() as directory, CalibrationServer(CalibrationControl(dispatcher),directory=directory):
            client=CalibrationClient(directory=directory);handle=client.initial()
            first=client.send(handle,8);dispatcher.advance()
            pending=session.calibration.pending.command
            now[0]=2.;session.poll(3.);dispatcher.advance()
            result=client.result(handle)
            self.assertEqual((result.request_id,result.outcome,result.raw_status),(first,'uncertain',None))
            self.assertEqual(session.calibration.state,CalibrationState.UNCERTAIN)
            query=client.query_tracker_state(handle);dispatcher.advance()
            identity,opcode=session.tracker_state_pending
            late=message(0x52,pending.message_id,pending.opcode)
            current=message(0x52,identity,opcode,body=field(8,'false'))
            usb.reads=[wrap_service_message(late,length_mode='total')+
                       wrap_service_message(current,length_mode='total')]
            session.poll(3.);dispatcher.advance()
            result=client.result(handle)
            self.assertEqual((result.request_id,result.outcome),(query,'state_inactive'))
            self.assertEqual(session.calibration.state,CalibrationState.UNCERTAIN)
            writes=len(usb.writes)
            client.reconcile(handle,device_calibration_active=False);dispatcher.advance()
            self.assertEqual(session.calibration.state,CalibrationState.IDLE)
            self.assertEqual(client.result(handle).outcome,'reconciled')
            self.assertEqual(len(usb.writes),writes)
            client.release(handle)
        session.close()

    def test_lost_initial_reply_recovers_the_allocated_handle_without_resubmission(self):
        from unittest.mock import patch
        from sranipal_linux import calibration_client
        session = Session()
        control = CalibrationControl(CalibrationDispatcher(session))
        receive = calibration_client._receive
        calls = []
        def lose_first_reply(client, size):
            data = receive(client,size)
            calls.append(data)
            if len(calls)==1:
                raise ConnectionResetError('simulated lost reply')
            return data
        with tempfile.TemporaryDirectory() as directory, CalibrationServer(control,directory=directory), patch.object(
            control,'initial',wraps=control.initial
        ) as allocate, patch.object(control,'lookup_initial',wraps=control.lookup_initial) as lookup:
            client = CalibrationClient(directory=directory)
            with patch.object(calibration_client,'_receive',side_effect=lose_first_reply):
                handle = client.initial()
            self.assertEqual(allocate.call_count,1)
            token = allocate.call_args.kwargs['token']
            lookup.assert_called_once_with(token)
            self.assertEqual(control.lookup_initial(token),handle)
            client.release(handle)
            self.assertIsNone(control.lookup_initial(token))
            second = client.initial()
            self.assertNotEqual(second,handle)
            self.assertIsNone(control.lookup_initial(token))
            control.retire_on_disconnect()
            self.assertIsNone(control.lookup_initial(allocate.call_args.kwargs['token']))
            self.assertEqual(session.calls,[])

    def test_missing_or_unsupported_handle_lookup_preserves_uncertain_result(self):
        from unittest.mock import patch
        for failure in (None, CalibrationRejected(1)):
            client = CalibrationClient(directory='/unused')
            lost = CalibrationOutcomeUncertain('initial reply lost')
            with self.subTest(failure=failure), patch.object(client,'_request',side_effect=[lost,failure]) as request:
                with self.assertRaises(CalibrationOutcomeUncertain) as raised:
                    client.initial()
                self.assertIs(raised.exception,lost)
                initial, lookup = [call.args for call in request.call_args_list]
                self.assertEqual((initial[0], lookup[0]),(1,12))
                self.assertEqual(initial[1:],lookup[1:])

    def test_mutation_with_lost_reply_is_uncertain_and_not_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            path=str(Path(directory)/'eye-calibration.sock');requests=[];ready=threading.Event()
            def server():
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
                    listener.bind(path);listener.listen();ready.set()
                    with listener.accept()[0] as connection:
                        body=bytearray()
                        while len(body)<_REQUEST.size:
                            data=connection.recv(_REQUEST.size-len(body))
                            if not data:break
                            body.extend(data)
                        requests.append(bytes(body))
            worker=threading.Thread(target=server);worker.start();self.assertTrue(ready.wait(1))
            try:
                client=CalibrationClient(directory=directory)
                with self.assertRaises(CalibrationOutcomeUncertain):client.send(1,8)
            finally:worker.join(1)
            self.assertFalse(worker.is_alive());self.assertEqual(len(requests),1)
            self.assertEqual(_REQUEST.unpack(requests[0])[1:4],(3,1,8))

    def test_invalid_input_fails_before_connection(self):
        client=CalibrationClient(directory='/no/such/directory')
        for command,payload in ((10,(1,2)),(10,(1,2,float('nan'))),(7,True),(8,(1,2,3))):
            with self.assertRaises(ValueError):client.send(1,command,payload)

    def test_explicit_reconciliation_is_serialized_and_sends_no_device_command(self):
        from sranipal_linux.calibration import CalibrationState
        with tempfile.TemporaryDirectory() as directory:
            session=Session();dispatcher=CalibrationDispatcher(session)
            with CalibrationServer(CalibrationControl(dispatcher),directory=directory):
                client=CalibrationClient(directory=directory);handle=client.initial()
                with self.assertRaises(CalibrationRejected):client.reconcile(handle,device_calibration_active=True)
                client.send(handle,8);dispatcher.advance()
                session.calibration.transport_failed();dispatcher.advance()
                self.assertEqual(client.result(handle).outcome,'uncertain')
                before=list(session.calls)
                client.reconcile(handle,device_calibration_active=True)
                self.assertEqual(session.calibration.state,CalibrationState.UNCERTAIN)
                self.assertEqual(session.calls,before)
                dispatcher.advance()
                self.assertEqual(session.calls,before)
                self.assertEqual(session.calibration.state,CalibrationState.ACTIVE)
                result=client.result(handle)
                self.assertEqual(result.outcome,'reconciled');self.assertIsNone(result.raw_status)
                client.send(handle,12);dispatcher.advance();session.reply();dispatcher.advance()
                client.release(handle)

    def test_reconciliation_requires_known_handle_explicit_boolean_and_empty_mailbox(self):
        from sranipal_linux.calibration import CalibrationState
        with tempfile.TemporaryDirectory() as directory:
            session=Session();dispatcher=CalibrationDispatcher(session)
            with CalibrationServer(CalibrationControl(dispatcher),directory=directory):
                client=CalibrationClient(directory=directory);handle=client.initial()
                with self.assertRaises(ValueError):client.reconcile(handle,device_calibration_active=1)
                session.calibration.state=CalibrationState.UNCERTAIN
                with self.assertRaises(CalibrationRejected):client.reconcile(handle+1,device_calibration_active=False)
                client.reconcile(handle,device_calibration_active=False)
                with self.assertRaises(CalibrationRejected):client.reconcile(handle,device_calibration_active=False)
                dispatcher.advance();self.assertEqual(client.result(handle).outcome,'reconciled')
                self.assertEqual(session.calibration.state,CalibrationState.IDLE)
                client.release(handle)

    def test_detailed_result_distinguishes_missing_archive_from_device_rejection(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, XDG_STATE_HOME=directory):
            session = Session()
            dispatcher = CalibrationDispatcher(session)
            with CalibrationServer(CalibrationControl(dispatcher), directory=directory):
                client = CalibrationClient(directory=directory)
                handle = client.initial()
                self.assertIsNone(client.inspect_result(handle))
                request = client.restore_local(handle)
                dispatcher.advance()
                result = client.inspect_result(handle)
                self.assertEqual((result.request_id, result.outcome, result.raw_status), (request, 'rejected', None))
                self.assertIn('No local calibration profile', result.detail)
                self.assertEqual(client.result(handle).request_id, request)
                request = client.send(handle, 8)
                dispatcher.advance()
                session.reply(17)
                dispatcher.advance()
                result = client.inspect_result(handle)
                self.assertEqual((result.request_id, result.raw_status, result.detail), (request, 17, None))

    def test_detailed_read_falls_back_only_when_server_lacks_operation(self):
        from unittest.mock import patch
        client = CalibrationClient(directory='/unused')
        for status in (1, 1025):
            with patch.object(client, '_request', side_effect=[CalibrationRejected(status), None]) as request:
                if status == 1:
                    self.assertIsNone(client.inspect_result(2))
                    self.assertEqual([c.args for c in request.call_args_list], [(11, 2), (4, 2)])
                else:
                    with self.assertRaises(CalibrationRejected):
                        client.inspect_result(2)
                    request.assert_called_once_with(11, 2)
