import unittest
from sranipal_linux.calibration_control import CalibrationControl
from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
from test_calibration_dispatcher import Session

class ControlTests(unittest.TestCase):
    def setUp(self):
        self.session=Session();self.box=CalibrationDispatcher(self.session);self.control=CalibrationControl(self.box)

    def test_handle_lifecycle_and_retryable_result_poll(self):
        handle=self.control.initial()
        with self.assertRaises(RuntimeError):self.control.initial()
        self.control.send(handle,8);self.assertIsNone(self.control.result(handle))
        with self.assertRaises(RuntimeError):self.control.release(handle)
        self.box.advance();self.session.reply();self.box.advance()
        self.assertEqual(self.control.result(handle).htc_error,0)
        self.assertEqual(self.control.result(handle).htc_error,0)
        with self.assertRaises(RuntimeError):self.control.release(handle)
        self.control.send(handle,12);self.assertIsNone(self.control.result(handle))
        self.box.advance();self.session.reply();self.box.advance()
        self.control.release(handle)
        new=self.control.initial();self.assertNotEqual(handle,new)
        with self.assertRaises(ValueError):self.control.result(handle)
        self.assertIsNone(self.control.result(new))

    def test_restarted_service_rejects_previous_process_handle(self):
        import subprocess
        import sys
        import tempfile
        from pathlib import Path
        script = """
import sys
sys.path.insert(0, sys.argv[2])
from test_calibration_dispatcher import Session
from sranipal_linux.eye_service import EyeService, EyeServiceState
from sranipal_linux.calibration_client import CalibrationClient, CalibrationRejected

session = Session()
service = EyeService(session, clock_method='ctrl1', sync_interval=5,
                     pipeline=object(), publisher=lambda _: None)
service.state = EyeServiceState.STREAMING
server = service.enable_calibration_api(directory=sys.argv[1], no_local_profile=True)
try:
    client = CalibrationClient(directory=sys.argv[1])
    handle = client.initial()
    if len(sys.argv) > 3:
        try:
            client.send(int(sys.argv[3]), 8)
        except CalibrationRejected as error:
            assert error.status == 1025
        else:
            raise AssertionError('Restart accepted a stale calibration handle')
        service.calibration_dispatcher.advance()
        assert not session.calls
        client.send(handle, 8)
        service.calibration_dispatcher.advance()
        assert session.calls == [('start', ())]
    print(handle)
finally:
    server.close()
"""
        with tempfile.TemporaryDirectory() as directory:
            cmd = [sys.executable, '-c', script, directory, str(Path(__file__).resolve().parent)]
            previous = int(subprocess.check_output(cmd, timeout=10))
            current = int(subprocess.check_output(cmd + [str(previous)], timeout=10))
            self.assertEqual(current, previous + 1)

    def test_concurrent_allocations_share_one_committed_counter(self):
        import tempfile
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        with tempfile.TemporaryDirectory() as directory:
            ready = Barrier(4)
            def reserve():
                control = CalibrationControl(self.box, handle_directory=directory)
                ready.wait(timeout=2)
                return control.initial()
            with ThreadPoolExecutor(4) as pool:
                futures = [pool.submit(reserve) for _ in range(4)]
                ids = sorted(future.result(timeout=2) for future in futures)
            self.assertEqual(ids, list(range(ids[0], ids[0] + 4)))

    def test_corrupt_handle_store_refuses_allocation(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'calibration-handles.sqlite3'
            path.write_bytes(b'unreadable counter')
            control = CalibrationControl(self.box, handle_directory=directory)
            with self.assertRaisesRegex(RuntimeError, 'reserve a calibration handle'):
                control.initial(token=(1,2))
            self.assertIsNone(control.lookup_initial((1,2)))
            self.assertEqual(self.session.calls, [])
            self.assertEqual(path.read_bytes(), b'unreadable counter')

    def test_result_is_not_lost_when_new_command_rejected(self):
        h=self.control.initial();self.control.send(h,8);self.box.advance();self.session.reply();self.box.advance()
        result=self.control.result(h)
        with self.assertRaises(ValueError):self.control.send(h,99)
        self.assertEqual(self.control.result(h),result)

    def test_unread_result_is_retired_on_release(self):
        h=self.control.initial();self.control.send(h,8);self.box.advance();self.session.reply(9);self.box.advance()
        self.control.release(h);new=self.control.initial()
        self.control.send(new,8)
        self.assertIsNone(self.control.result(new))

    def test_disconnect_after_stop_with_and_without_client_poll(self):
        for poll in ('unread', 'peeked', 'consumed'):
            for policy, status, uncertain in (
                    (True, 0, False), (True, 1, True), (False, 0, True), (False, 0x20000508, False)):
                with self.subTest(poll=poll, policy=policy, status=status):
                    session = Session()
                    box = CalibrationDispatcher(session)
                    control = CalibrationControl(box)
                    if policy:
                        box.set_no_local_profile()
                    handle = control.initial()
                    control.send(handle, 8)
                    box.advance()
                    session.reply()
                    box.advance()
                    control.result(handle)
                    control.send(handle, 12)
                    box.advance()
                    session.reply(status)
                    box.advance()
                    if poll != 'unread':
                        control.result(handle, consume=poll == 'consumed')
                    box.close()
                    self.assertEqual(control.retire_on_disconnect(), uncertain)

    def test_disconnect_cancels_queued_work_without_forgetting_prior_device_state(self):
        for active in (False, True):
            for poll in (False, True):
                with self.subTest(active=active, poll=poll):
                    session = Session()
                    dispatcher = CalibrationDispatcher(session)
                    control = CalibrationControl(dispatcher)
                    handle = control.initial()
                    if active:
                        control.send(handle, 8)
                        dispatcher.advance()
                        session.reply()
                        dispatcher.advance()
                        control.result(handle)
                    calls = list(session.calls)
                    control.send(handle, 12 if active else 8)
                    if poll:
                        dispatcher.close()
                        self.assertEqual(control.result(handle, consume=True).outcome, 'cancelled')
                    self.assertEqual(control.retire_on_disconnect(), active)
                    dispatcher.advance()
                    self.assertEqual(session.calls, calls)

    def test_disconnect_during_start_write_retires_handle_without_replay(self):
        from threading import Event, Thread
        from unittest.mock import patch
        from sranipal_linux.calibration_control import CalibrationNotInitializedError

        entered, resume = Event(), Event()
        send = self.session.calibrate
        def delayed_write(*args):
            entered.set()
            resume.wait(2)
            return send(*args)

        handle = self.control.initial()
        self.control.send(handle, 8)
        with patch.object(self.session, 'calibrate', side_effect=delayed_write):
            worker = Thread(target=self.box.advance)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(self.control.retire_on_disconnect())
                with self.assertRaises(CalibrationNotInitializedError):
                    self.control.result(handle)
            finally:
                resume.set()
                worker.join(2)
            self.assertFalse(worker.is_alive())
        self.box.advance()
        self.assertEqual(self.session.calls, [('start', ())])
        self.assertTrue(self.control.retire_on_disconnect())

    def test_new_command_after_confirmed_stop_blocks_reconnect(self):
        self.box.set_no_local_profile()
        handle = self.control.initial()
        for command in (8, 12):
            self.control.send(handle, command)
            self.box.advance()
            self.session.reply()
            self.box.advance()
            self.control.result(handle, consume=True)
        self.control.send(handle, 8)
        self.box.advance()
        self.box.close()
        self.assertTrue(self.control.retire_on_disconnect())

    def test_settled_idle_operations_do_not_block_reconnect(self):
        for command, payload, status in ((7,.0625,0),(7,.0625,17),(8,None,17),(10,(0.,0.,1.),None)):
            for consume in (False, True):
                with self.subTest(command=command,status=status,consume=consume):
                    session = Session()
                    box = CalibrationDispatcher(session)
                    control = CalibrationControl(box)
                    h = control.initial()
                    control.send(h,command,payload)
                    box.advance()
                    if status is not None:
                        session.reply(status)
                        box.advance()
                    if consume:
                        self.assertIsNotNone(control.result(h,consume=True))
                    session.calibration.disconnect()
                    self.assertFalse(control.retire_on_disconnect())

    def test_lens_ack_does_not_clear_unresolved_stop_followup(self):
        handle = self.control.initial()
        for command, payload in ((8,None),(12,None),(7,.0625)):
            self.control.send(handle, command, payload)
            self.box.advance()
            self.session.reply()
            self.box.advance()
            result = self.control.result(handle,consume=True)
            self.assertEqual(result.device_status,0)
        self.assertTrue(self.control.retire_on_disconnect())

    def test_reconnect_remembers_completed_reconciliation_after_session_disconnect(self):
        for active in (False, True):
            for consume in (False, True):
                with self.subTest(active=active,consume=consume):
                    session = Session()
                    box = CalibrationDispatcher(session)
                    control = CalibrationControl(box)
                    h = control.initial()
                    control.send(h,8)
                    box.advance()
                    session.calibration.transport_failed()
                    box.advance()
                    self.assertEqual(control.result(h).outcome,'uncertain')
                    control.reconcile(h,active)
                    box.advance()
                    if consume:
                        self.assertEqual(control.result(h,consume=True).outcome,'reconciled')
                    session.calibration.disconnect()
                    self.assertEqual(control.retire_on_disconnect(),active)
                    self.assertEqual(session.calls,[('start',())])

    def test_reconnect_waits_for_successful_restore_followup(self):
        from sranipal_linux.calibration_restore import CalibrationRestorePlan
        from sranipal_linux.calibration_results import CalibrationArchive
        for status in (None, 17, 0):
            with self.subTest(status=status):
                session = Session()
                box = CalibrationDispatcher(session)
                box.set_stop_restore_plan(CalibrationRestorePlan(1, 2, CalibrationArchive('device-1', b'profile')))
                control = CalibrationControl(box)
                handle = control.initial()
                for command in (8, 12):
                    control.send(handle, command)
                    box.advance()
                    session.reply()
                    box.advance()
                    control.result(handle)
                self.assertEqual(session.calls[-1], ('apply', (b'profile',)))
                if status is not None:
                    session.reply(status)
                    box.advance()
                box.close()
                self.assertEqual(control.retire_on_disconnect(), status != 0)
                self.assertEqual(len(session.calls), 3)
