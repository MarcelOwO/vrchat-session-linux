import unittest
from sranipal_linux.calibration_client import CalibrationResult,CalibrationOutcomeUncertain
from sranipal_linux.calibration_sequence import CalibrationSequence,SequenceState

class Client:
    def __init__(self):self.calls=[];self.reply=None
    def send(self,handle,command,payload=None):
        self.calls.append((handle,command,payload));self.reply=None;return len(self.calls)
    def result(self,handle):
        if self.reply is None or self.reply.request_id is not None:return self.reply
        return CalibrationResult(self.reply.raw_status,self.reply.htc_status,self.reply.outcome,len(self.calls))

class Presenter:
    def __init__(self):self.calls=[]
    def present(self,point,index,total):self.calls.append(('present',point,index,total))
    def clear(self):self.calls.append(('clear',))

class SequenceTests(unittest.TestCase):
    def test_explicit_target_confirmation_and_acknowledged_sequence(self):
        client=Client();presenter=Presenter();targets=((0,0,1),(.1,0,1))
        sequence=CalibrationSequence(client,5,targets,presenter)
        sequence.start();self.assertEqual(client.calls,[(5,8,None)])
        self.assertIsNone(sequence.advance());self.assertEqual(presenter.calls,[])
        client.reply=CalibrationResult(0,0,'acknowledged');sequence.advance()
        self.assertEqual(presenter.calls,[('present',targets[0],0,2)])
        sequence.confirm_target();self.assertEqual(client.calls[-1],(5,10,targets[0]))
        with self.assertRaises(RuntimeError):sequence.confirm_target()
        client.reply=CalibrationResult(0,0,'acknowledged');sequence.advance()
        self.assertEqual(presenter.calls[-1],('present',targets[1],1,2))
        sequence.confirm_target();client.reply=CalibrationResult(0,0,'acknowledged');sequence.advance()
        self.assertEqual(sequence.state,SequenceState.READY_TO_COMPUTE)
        self.assertEqual(presenter.calls[-1],('clear',))
        sequence.compute();client.reply=CalibrationResult(0,0,'acknowledged');sequence.advance()
        sequence.stop();client.reply=CalibrationResult(0,0,'acknowledged');sequence.advance()
        self.assertEqual(sequence.state,SequenceState.COMPLETE)
        self.assertEqual([call[1] for call in client.calls],[8,10,10,11,12])

    def test_rejection_and_unknown_stop_result_never_retry(self):
        for result,state in ((CalibrationResult(7,319,'acknowledged'),SequenceState.FAILED),
                             (CalibrationResult(0,None,'acknowledged'),SequenceState.UNCERTAIN),
                             (CalibrationResult(None,None,'uncertain'),SequenceState.UNCERTAIN)):
            client=Client();presenter=Presenter();seq=CalibrationSequence(client,1,((0,0,1),),presenter)
            seq.start();client.reply=result;seq.advance()
            self.assertEqual(seq.state,state);self.assertEqual(len(client.calls),1)
            with self.assertRaises(RuntimeError):seq.advance()
            self.assertEqual(presenter.calls,[('clear',)])

    def test_explicit_clear_waits_for_ack_before_representing_target(self):
        client=Client();presenter=Presenter();seq=CalibrationSequence(client,1,((0,0,1),),presenter)
        seq.start();client.reply=CalibrationResult(0,0,'acknowledged');seq.advance()
        seq.clear_before_collection()
        self.assertEqual(client.calls[-1][1],9);self.assertEqual(presenter.calls[-1],('clear',))
        with self.assertRaises(RuntimeError):seq.confirm_target()
        client.reply=CalibrationResult(0,0,'acknowledged');seq.advance()
        self.assertEqual(seq.state,SequenceState.TARGET_READY)
        self.assertEqual(presenter.calls[-1][0],'present')

    def test_cancel_requires_idle_and_waits_for_stop_acknowledgment(self):
        client=Client();presenter=Presenter();seq=CalibrationSequence(client,1,((0,0,1),),presenter)
        with self.assertRaises(RuntimeError):seq.cancel()
        seq.start()
        with self.assertRaises(RuntimeError):seq.cancel()
        client.reply=CalibrationResult(0,0,'acknowledged');seq.advance()
        seq.cancel();self.assertEqual(seq.state,SequenceState.CANCELLING)
        self.assertEqual(client.calls[-1][1],12);self.assertEqual(presenter.calls[-1],('clear',))
        self.assertIsNone(seq.advance())
        client.reply=CalibrationResult(0,0,'acknowledged');seq.advance()
        self.assertEqual(seq.state,SequenceState.CANCELLED)

    def test_cancel_does_not_treat_incomplete_stop_as_success(self):
        client=Client();seq=CalibrationSequence(client,1,((0,0,1),),Presenter())
        seq.start();client.reply=CalibrationResult(0,0,'acknowledged');seq.advance()
        seq.cancel();client.reply=CalibrationResult(0,None,'acknowledged');seq.advance()
        self.assertEqual(seq.state,SequenceState.UNCERTAIN)

    def test_presenter_failure_allows_explicit_stop_after_acknowledged_start(self):
        class Broken(Presenter):
            def present(self,*args):raise RuntimeError('display failed')
            def clear(self):raise RuntimeError('hide failed')
        client=Client();seq=CalibrationSequence(client,1,((0,0,1),),Broken())
        seq.start();client.reply=CalibrationResult(0,0,'acknowledged')
        with self.assertRaisesRegex(RuntimeError,'display failed'):seq.advance()
        self.assertEqual(seq.state,SequenceState.PRESENTATION_FAILED)
        self.assertEqual([x[1] for x in client.calls],[8])
        seq.cancel()
        self.assertEqual(seq.state,SequenceState.CANCELLING)
        self.assertEqual(str(seq.cancel_presentation_error),'hide failed')
        self.assertEqual([x[1] for x in client.calls],[8,12])
        client.reply=CalibrationResult(0,0,'acknowledged');seq.advance()
        self.assertEqual(seq.state,SequenceState.CANCELLED)

    def test_lost_send_response_marks_uncertain_without_retry(self):
        class Lost(Client):
            def send(self,*args):self.calls.append(args);raise CalibrationOutcomeUncertain('lost')
        client=Lost();seq=CalibrationSequence(client,1,((0,0,1),),Presenter())
        with self.assertRaises(CalibrationOutcomeUncertain):seq.start()
        self.assertEqual(seq.state,SequenceState.UNCERTAIN)
        with self.assertRaises(RuntimeError):seq.start()
        self.assertEqual(len(client.calls),1)

    def test_other_client_result_is_not_accepted_as_current_command(self):
        client=Client();presenter=Presenter();seq=CalibrationSequence(client,1,((0,0,1),),presenter)
        seq.start();client.reply=CalibrationResult(0,0,'acknowledged',99)
        seq.advance();self.assertEqual(seq.state,SequenceState.UNCERTAIN)
        self.assertEqual(presenter.calls,[('clear',)]);self.assertEqual(len(client.calls),1)

    def test_lost_or_replaced_result_survives_a_hide_error(self):
        class BrokenHide(Presenter):
            def clear(self): raise RuntimeError('overlay unavailable')
        for result in (CalibrationResult(None,None,'uncertain',1),
                       CalibrationResult(0,0,'acknowledged',99)):
            with self.subTest(result=result):
                client=Client()
                sequence=CalibrationSequence(client,1,((0,0,1),),BrokenHide())
                sequence.start()
                client.reply=result
                self.assertEqual(sequence.advance(),result)
                self.assertEqual(sequence.state,SequenceState.UNCERTAIN)
                self.assertEqual(str(sequence.result_presentation_error),'overlay unavailable')
                with self.assertRaises(RuntimeError):sequence.cancel()
                self.assertEqual([call[1] for call in client.calls],[8])

    def test_invalid_targets_are_rejected_before_any_command(self):
        client=Client()
        for targets in ((),((0,0),),((0,0,1),(0,0,1)),((0,0,1),(0,0,1+1e-10)),((0,float('nan'),1),)):
            with self.subTest(targets=targets),self.assertRaises(ValueError):
                CalibrationSequence(client,1,targets,Presenter())
        self.assertEqual(client.calls,[])

    def test_real_local_control_bridge_keeps_unresolved_stop_uncertain(self):
        import tempfile
        from sranipal_linux.calibration_client import CalibrationClient
        from sranipal_linux.calibration_control import CalibrationControl
        from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
        from sranipal_linux.calibration_server import CalibrationServer
        from test_calibration_dispatcher import Session
        with tempfile.TemporaryDirectory() as directory:
            session=Session();dispatcher=CalibrationDispatcher(session);presenter=Presenter()
            with CalibrationServer(CalibrationControl(dispatcher),directory=directory):
                client=CalibrationClient(directory=directory);handle=client.initial()
                seq=CalibrationSequence(client,handle,((0,0,1),),presenter)
                def acknowledge():dispatcher.advance();session.reply();dispatcher.advance();seq.advance()
                seq.start();acknowledge()
                seq.confirm_target();acknowledge()
                seq.compute();acknowledge()
                seq.stop();acknowledge()
                self.assertEqual(seq.state,SequenceState.UNCERTAIN)
                self.assertEqual([operation for operation,_ in session.calls],['start','collect','compute','stop'])
                self.assertEqual(presenter.calls[-1],('clear',))

    def test_real_local_control_bridge_with_explicit_no_profile_policy(self):
        import tempfile
        from sranipal_linux.calibration_client import CalibrationClient
        from sranipal_linux.calibration_control import CalibrationControl
        from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
        from sranipal_linux.calibration_server import CalibrationServer
        from test_calibration_dispatcher import Session
        with tempfile.TemporaryDirectory() as directory:
            session=Session();dispatcher=CalibrationDispatcher(session);dispatcher.set_no_local_profile()
            with CalibrationServer(CalibrationControl(dispatcher),directory=directory):
                client=CalibrationClient(directory=directory);handle=client.initial()
                seq=CalibrationSequence(client,handle,((0,0,1),),Presenter())
                def acknowledge(status=0):
                    dispatcher.advance()
                    session.reply(status)
                    dispatcher.advance()
                    seq.advance()
                seq.start();acknowledge()
                seq.confirm_target();acknowledge(17)
                self.assertEqual(seq.state, SequenceState.TARGET_REJECTED)
                seq.revisit_rejected_target()
                seq.confirm_target();acknowledge()
                seq.compute();acknowledge();seq.stop();acknowledge()
                self.assertEqual(seq.state,SequenceState.COMPLETE)
                client.release(handle)

    def test_real_bridge_detects_result_replaced_by_another_client(self):
        import tempfile
        from sranipal_linux.calibration_client import CalibrationClient
        from sranipal_linux.calibration_control import CalibrationControl
        from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
        from sranipal_linux.calibration_server import CalibrationServer
        from test_calibration_dispatcher import Session
        with tempfile.TemporaryDirectory() as directory:
            session=Session();box=CalibrationDispatcher(session);presenter=Presenter()
            with CalibrationServer(CalibrationControl(box),directory=directory):
                client=CalibrationClient(directory=directory);other=CalibrationClient(directory=directory)
                handle=client.initial();seq=CalibrationSequence(client,handle,((0,0,1),),presenter)
                seq.start();box.advance();session.reply();box.advance()
                first=other.result(handle)
                second_id=other.send(handle,9);box.advance();session.reply();box.advance()
                self.assertNotEqual(first.request_id,second_id)
                seq.advance();self.assertEqual(seq.state,SequenceState.UNCERTAIN)
                self.assertEqual(presenter.calls,[('clear',)])

    def test_operator_retries_only_rejected_target_after_fresh_fixation(self):
        from io import StringIO
        from unittest.mock import patch
        from sranipal_linux.calibration_vr_client import run
        targets = ((0,0,1), (.2,0,1))
        class RejectSecondOnce(Client):
            def result(self, handle):
                status = 17 if len(self.calls) == 3 else 0
                return CalibrationResult(status, 1026 if status else 0, 'acknowledged', len(self.calls))
        client, presenter = RejectSecondOnce(), Presenter()
        replies = iter(('', '', 'retry', '', '', ''))
        snapshots = []
        def answer(prompt):
            snapshots.append((len(client.calls), list(presenter.calls)))
            return next(replies)
        with patch('sranipal_linux.calibration_vr_client.target_feedback', return_value=''):
            seq = run(client, 1, targets, presenter, input_fn=answer, output=StringIO())
        self.assertEqual(seq.state, SequenceState.COMPLETE)
        self.assertEqual([call[1] for call in client.calls], [8,10,10,10,11,12])
        self.assertEqual([call[2] for call in client.calls if call[1] == 10], [*targets, targets[1]])
        self.assertEqual(snapshots[2][1][-1], ('clear',))
        self.assertEqual(snapshots[3][1][-1], ('present', targets[1], 1, 2))
        self.assertEqual(snapshots[2][0], snapshots[3][0])

    def test_ambiguous_collection_cannot_be_revisited(self):
        for reply in (CalibrationResult(None,None,'uncertain'), CalibrationResult(17,1026,'acknowledged',999)):
            client, presenter = Client(), Presenter()
            seq = CalibrationSequence(client, 1, ((0,0,1),), presenter)
            seq.start()
            client.reply = CalibrationResult(0,0,'acknowledged')
            seq.advance()
            seq.confirm_target()
            client.reply = reply
            seq.advance()
            with self.assertRaises(RuntimeError):
                seq.revisit_rejected_target()
            self.assertEqual(seq.state, SequenceState.UNCERTAIN)
            self.assertEqual(len(client.calls), 2)

    def test_automatic_profile_collects_remaining_targets_then_stops_after_rejection(self):
        from io import StringIO
        from sranipal_linux.calibration_vr_client import CalibrationCancelled, run
        from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS
        class RejectPoints(Client):
            def result(self, handle):
                rejected = self.calls[-1][1] == 10 and self.calls[-1][2] in WINDOWS_FIVE_TARGETS[1:3]
                return CalibrationResult(17 if rejected else 0, 1026 if rejected else 0,
                                         'acknowledged', len(self.calls))

        client, presenter = RejectPoints(), Presenter()
        with self.assertRaisesRegex(CalibrationCancelled, r'2 .*3 .*Calibration stopped'):
            run(client, 1, WINDOWS_FIVE_TARGETS, presenter, automatic=True, clear_before_collect=True,
                input_fn=self.fail, output=StringIO())
        self.assertEqual([cmd for _, cmd, _ in client.calls], [8, 9, 10, 10, 10, 10, 10, 12])
        self.assertEqual([point for _, cmd, point in client.calls if cmd == 10], list(WINDOWS_FIVE_TARGETS))
        self.assertEqual([call[1] for call in presenter.calls if call[0] == 'present'], list(WINDOWS_FIVE_TARGETS))

    def test_sdk_status_after_rejection_comes_from_last_target_and_no_compute_is_sent(self):
        from io import StringIO
        from sranipal_linux.calibration_vr_client import CalibrationCancelled, run
        for rejected, sdk in ((0,0),(1,1026)):
            class Replies(Client):
                def result(self, handle):
                    cmd = self.calls[-1][1]
                    index = sum(c[1] == 10 for c in self.calls) - 1
                    fail = cmd == 10 and index == rejected
                    return CalibrationResult(17 if fail else 0,1026 if fail else 0,'acknowledged',len(self.calls))
            client = Replies()
            with self.assertRaises(CalibrationCancelled) as caught:
                run(client, 1, [(0,0,1),(.1,0,1)], Presenter(), automatic=True, output=StringIO())
            self.assertEqual(caught.exception.exit_status(True), sdk)
            self.assertEqual(caught.exception.exit_status(False), 1)
            self.assertEqual([call[1] for call in client.calls],[8,10,10,12])

    def test_local_protocol_refusal_is_reported_to_sdk_and_retains_ownership_only_when_active(self):
        from io import StringIO
        from sranipal_linux.calibration_vr_client import CalibrationCancelled, CalibrationStartupRejected, run
        for denied, failure, commands in ((7,CalibrationStartupRejected,[7]), (10,CalibrationCancelled,[7,8,10,12])):
            class Unsupported(Client):
                def result(self, handle):
                    if self.calls[-1][1] == denied:
                        return CalibrationResult(None,1018,'rejected',len(self.calls))
                    return CalibrationResult(0,0,'acknowledged',len(self.calls))
            client = Unsupported()
            with self.assertRaises(failure) as caught:
                run(client,1,[(0,0,1)],Presenter(),automatic=True,ipd_meters=.064,output=StringIO())
            self.assertEqual(caught.exception.exit_status(True),1018)
            self.assertEqual([call[1] for call in client.calls],commands)

    def test_lost_result_read_can_be_repeated_without_submitting_the_point_again(self):
        from io import StringIO
        from sranipal_linux.calibration_client import CalibrationReadUnavailable
        from sranipal_linux.calibration_vr_client import run
        class InterruptedRead(Client):
            reads = 0
            def result(self, handle):
                if self.calls[-1][1] == 10:
                    self.reads += 1
                    if self.reads == 1:
                        raise CalibrationReadUnavailable('read interrupted')
                return CalibrationResult(0,0,'acknowledged',len(self.calls))
        client = InterruptedRead()
        seq = run(client, 1, [(0,0,1)], Presenter(), automatic=True, output=StringIO(), sleep=lambda _: None)
        self.assertEqual(seq.state, SequenceState.COMPLETE)
        self.assertEqual(client.reads, 2)
        self.assertEqual([call[1] for call in client.calls],[8,10,11,12])

    def test_dashboard_activation_with_pending_collection_waits_for_reply_and_only_then_stops(self):
        from io import StringIO
        from sranipal_linux.calibration_fit import FittingCancelled
        from sranipal_linux.calibration_vr_client import CalibrationDashboardCancelled, run
        for drop, failure, commands in ((False,CalibrationDashboardCancelled,[8,10,12]),
                                         (True,TimeoutError,[8,10])):
            trace = []
            class Device(Client):
                waiting = True
                def result(self, handle):
                    cmd = self.calls[-1][1]
                    if cmd == 10 and (drop or self.waiting):
                        self.waiting=False
                        trace.append('pending')
                        return None
                    trace.append(cmd)
                    return CalibrationResult(0,0,'acknowledged',len(self.calls))
            client = Device()
            class Display(Presenter):
                opened = False
                def check_dashboard(self):
                    if 'pending' in trace and not self.opened:
                        self.opened = True
                        raise FittingCancelled()
            display = Display()
            now = [0.]
            with self.assertRaises(failure) as caught:
                run(client,1,[(0,0,1),(.1,0,1)],display,automatic=True,timeout=.15,
                    clock=lambda:now[0],sleep=lambda dt:now.__setitem__(0,now[0]+dt),output=StringIO())
            self.assertEqual([call[1] for call in client.calls],commands)
            self.assertEqual([call for call in display.calls if call[0]=='present'],[('present',(0,0,1),0,2)])
            if not drop:
                self.assertEqual(caught.exception.sdk_status,2002)
                self.assertEqual(trace, [8,'pending',10,12])
            self.assertEqual(display.calls[-1],('clear',))

    def test_automatic_sequence_halts_on_ambiguous_collection(self):
        from io import StringIO
        from sranipal_linux.calibration_vr_client import run
        class LostReply(Client):
            def result(self, handle):
                if self.calls[-1][1] == 10:
                    return CalibrationResult(None, None, 'uncertain', len(self.calls))
                return CalibrationResult(0, 0, 'acknowledged', len(self.calls))
        client = LostReply()
        with self.assertRaisesRegex(RuntimeError, 'uncertain'):
            run(client, 1, [(0, 0, 1), (.1, 0, 1)], Presenter(), automatic=True,
                input_fn=self.fail, output=StringIO())
        self.assertEqual([cmd for _, cmd, _ in client.calls], [8, 10])
