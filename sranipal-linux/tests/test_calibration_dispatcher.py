import unittest
import threading
from types import SimpleNamespace
from sranipal_linux.calibration import CalibrationSession,CalibrationReply,CalibrationState
from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
from sranipal_linux.tobii_commands import calibration_point_from_htc

class Session:
    def __init__(self):
        self.calibration=CalibrationSession();self.calls=[];self.unit_info={'serial':'device-1'}
    def calibrate(self,operation,*args):
        self.calls.append((operation,args))
        return getattr(self.calibration,operation)(*args)
    def reply(self,status=0):
        cmd=self.calibration.pending.command
        self.calibration.accept(CalibrationReply(cmd.message_id,cmd.opcode,status))

class DispatcherTests(unittest.TestCase):
    def test_start_rejection_and_lost_or_replaced_responses(self):
        for completion in ('rejected', 'missing', 'different_id', 'different_opcode', 'pending'):
            with self.subTest(completion=completion):
                session = Session()
                box = CalibrationDispatcher(session)
                box.submit(8)
                box.advance()
                session.reply(0x20000508)
                original = session.calibration.last_reply
                if completion == 'missing':
                    session.calibration.last_reply = None
                elif completion == 'different_id':
                    session.calibration.last_reply = CalibrationReply(original.message_id+1, original.opcode, 0)
                elif completion == 'different_opcode':
                    session.calibration.last_reply = CalibrationReply(original.message_id, 1020, 0)
                elif completion == 'pending':
                    replacement = session.calibration.start()
                box.advance()
                result = box.take_result()
                if completion == 'rejected':
                    self.assertEqual((result.outcome,result.device_status,result.htc_error), ('acknowledged',0x20000508,1))
                else:
                    self.assertEqual((result.outcome,result.device_status,result.htc_error), ('uncertain',None,None))
                self.assertFalse(box.busy)
                box.advance()
                self.assertIsNone(box.take_result())
                self.assertEqual(session.calls,[('start',())])
                if completion == 'pending':
                    self.assertIs(session.calibration.pending.command, replacement)

    def test_tracker_state_result_requires_the_submitted_transaction(self):
        from test_eye_device_control import QueryLink
        from test_tracker_state import field
        from sranipal_linux.eye_session import EyeSession,SessionState
        from sranipal_linux.tobii_protocol import ServiceMessage
        for replacement in ('pending','complete','closed','original'):
            with self.subTest(replacement=replacement):
                session=EyeSession(QueryLink(),response_profile='platform-service')
                session.state=SessionState.STREAMING;box=CalibrationDispatcher(session)
                box.submit_tracker_state_query();box.advance()
                box.advance();self.assertIsNone(box.take_result())
                session.link.batch=SimpleNamespace(responses=((None,session.link.reply(field(8,'true'))),),expired_requests=(),events=())
                session.poll(1)
                if replacement in ('pending','complete'):
                    other=session.query_tracker_state()
                    if replacement=='complete':
                        session.link.batch=SimpleNamespace(responses=((None,ServiceMessage(0x52,other.message_id,0,1490,0,field(8,'false'))),),expired_requests=(),events=())
                        session.poll(1)
                elif replacement=='closed':session.close()
                box.advance();result=box.take_result()
                self.assertEqual(result.outcome,'state_active' if replacement=='original' else 'uncertain')
                box.advance();self.assertIsNone(box.take_result())
                self.assertEqual(len(session.link.commands),2 if replacement in ('pending','complete') else 1)
                box.close();session.close()

    def test_acknowledgment_and_converted_target(self):
        session=Session();box=CalibrationDispatcher(session)
        box.submit(8);self.assertEqual(session.calls,[])
        box.advance();self.assertTrue(box.busy);self.assertIsNone(box.take_result())
        with self.assertRaises(RuntimeError):box.submit(8)
        session.reply();box.advance()
        with self.assertRaises(RuntimeError):box.submit(10,(.1,.2,.3))
        self.assertEqual(box.take_result().outcome,'acknowledged')
        box.submit(10,(.1,.2,.3));box.advance()
        self.assertEqual(session.calls[-1],('collect',(calibration_point_from_htc((.1,.2,.3)),)))
        session.reply(7);box.advance()
        self.assertEqual(box.take_result().device_status,7)

    def test_unsupported_and_rejected_commands_never_send(self):
        session=Session();box=CalibrationDispatcher(session)
        for command,payload in ((6,None),(7,None),(8,(1,)),(10,(1,2)),(True,None)):
            with self.subTest(command=command),self.assertRaises(ValueError):box.submit(command,payload)
        self.assertEqual(session.calls,[])
        box.submit(9);box.advance()
        self.assertEqual(box.take_result().outcome,'rejected')
        self.assertEqual(session.calibration.state,CalibrationState.IDLE)

    def test_timeout_or_close_never_retries(self):
        session=Session();box=CalibrationDispatcher(session)
        box.submit(8);box.advance();session.calibration.transport_failed();box.advance()
        self.assertEqual(box.take_result().outcome,'uncertain');box.advance()
        self.assertEqual(len(session.calls),1)
        box.close()
        with self.assertRaises(RuntimeError):box.submit(8)
        other=CalibrationDispatcher(Session());other.submit(8);other.close()
        self.assertEqual(other.take_result().outcome,'cancelled')
        other=CalibrationDispatcher(Session());other.submit(8);other.advance();other.close()
        self.assertEqual(other.take_result().outcome,'uncertain')

    def test_close_if_idle_rejects_busy_and_blocks_future_submission(self):
        box=CalibrationDispatcher(Session());box.submit(8)
        with self.assertRaises(RuntimeError):box.close_if_idle()
        box.advance();box.session.reply();box.advance();box.close_if_idle()
        self.assertEqual(box.take_result().device_status,0)
        with self.assertRaises(RuntimeError):box.submit(8)

    def test_only_source_checked_replies_receive_htc_error(self):
        session=Session();box=CalibrationDispatcher(session)
        box.submit(8);box.advance();session.reply();box.advance()
        self.assertEqual(box.take_result().htc_error,0)
        box.submit(9);box.advance();session.reply(0x20000508);box.advance()
        result=box.take_result()
        self.assertEqual((result.device_status,result.htc_error),(0x20000508,1026))

    def test_close_does_not_wait_for_blocked_device_write(self):
        session=Session();entered=threading.Event();proceed=threading.Event()
        original=session.calibrate
        def blocked(*args):
            entered.set()
            if not proceed.wait(2):raise RuntimeError('test did not release write')
            return original(*args)
        session.calibrate=blocked;box=CalibrationDispatcher(session);box.submit(8)
        worker=threading.Thread(target=box.advance);worker.start()
        try:
            self.assertTrue(entered.wait(1))
            box.close()
            self.assertEqual(box.take_result().outcome,'uncertain')
        finally:
            proceed.set();worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(box.take_result())

    def test_explicit_restore_waits_for_apply_acknowledgment(self):
        from sranipal_linux.calibration_restore import CalibrationRestorePlan
        from sranipal_linux.calibration_results import CalibrationArchive
        session=Session();box=CalibrationDispatcher(session)
        box.submit(8);box.advance();session.reply();box.advance();box.take_result()
        box.set_stop_restore_plan(CalibrationRestorePlan(10,20,CalibrationArchive('device-1',b'profile')))
        box.submit(12);box.advance();session.reply();box.advance()
        self.assertIsNone(box.take_result())
        self.assertEqual(session.calls[-1],('apply',(b'profile',)))
        session.reply();box.advance();result=box.take_result()
        self.assertEqual((result.command,result.device_status,result.followup_status,result.htc_error),(12,0,0,0))

    def test_restore_plan_identity_and_unchanged_profile(self):
        from sranipal_linux.calibration_restore import CalibrationRestorePlan
        from sranipal_linux.calibration_results import CalibrationArchive
        session=Session();box=CalibrationDispatcher(session)
        with self.assertRaises(ValueError):box.set_stop_restore_plan(CalibrationRestorePlan(1,2,CalibrationArchive('other',b'blob')))
        box.submit(8);box.advance();session.reply();box.advance();box.take_result()
        box.set_stop_restore_plan(CalibrationRestorePlan(5,5))
        box.submit(12);box.advance();session.reply();box.advance()
        self.assertEqual(box.take_result().htc_error,0)
        self.assertNotIn('apply',[call[0] for call in session.calls])

    def test_explicit_no_local_profile_completes_stop_without_restore(self):
        from sranipal_linux.calibration_restore import CalibrationRestorePlan
        session=Session();box=CalibrationDispatcher(session);box.set_no_local_profile()
        with self.assertRaises(RuntimeError):box.set_stop_restore_plan(CalibrationRestorePlan(1,1))
        box.submit(8);box.advance();session.reply();box.advance();box.take_result()
        box.submit(12);box.advance();session.reply();box.advance();result=box.take_result()
        self.assertEqual((result.outcome,result.device_status,result.htc_error),('acknowledged',0,0))
        self.assertEqual([operation for operation,_ in session.calls],['start','stop'])

    def test_without_explicit_policy_successful_stop_is_still_unknown(self):
        session=Session();box=CalibrationDispatcher(session)
        box.submit(8);box.advance();session.reply();box.advance();box.take_result()
        box.submit(12);box.advance();session.reply();box.advance()
        self.assertIsNone(box.take_result().htc_error)

    def test_restore_failure_and_timeout_are_not_reported_as_success(self):
        from sranipal_linux.calibration_restore import CalibrationRestorePlan
        from sranipal_linux.calibration_results import CalibrationArchive
        for outcome in ('rejection','timeout','close'):
            with self.subTest(outcome=outcome):
                session=Session();box=CalibrationDispatcher(session)
                box.submit(8);box.advance();session.reply();box.advance();box.take_result()
                box.set_stop_restore_plan(CalibrationRestorePlan(1,2,CalibrationArchive('device-1',b'p')))
                box.submit(12);box.advance();session.reply();box.advance()
                if outcome=='timeout':session.calibration.transport_failed()
                elif outcome=='close':box.close()
                else:session.reply(0x20000508)
                box.advance();result=box.take_result()
                if outcome!='rejection':
                    self.assertEqual((result.outcome,result.device_status,result.followup_status,result.htc_error),
                                     ('uncertain',0,None,None))
                else:self.assertEqual((result.followup_status,result.htc_error),(0x20000508,1026))
                box.advance();self.assertEqual([c[0] for c in session.calls].count('apply'),1)
