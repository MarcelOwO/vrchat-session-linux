import struct
import unittest
from sranipal_linux.calibration import CalibrationReply,CalibrationState
from sranipal_linux.calibration_workflow import CalibrationWorkflow,WorkflowState
from sranipal_linux.eye_session import EyeSession,SessionState
from test_eye_session import Link

class WorkflowTests(unittest.TestCase):
    def test_original_command_error_mapping_for_collect_and_discard(self):
        w=self.workflow;self.assertEqual(self.ack(w.start()).htc_error,0)
        for point in ((.2,.3),(.2,.3,1)):
            for operation in (w.collect,w.discard):
                update=self.ack(operation(point),0x20000508)
                self.assertFalse(update.accepted)
                self.assertEqual((update.device_status,update.htc_error),(0x20000508,1026))
                self.assertEqual(w.state,WorkflowState.COLLECTING)
        self.assertIsNone(self.ack(w.stop()).htc_error)

    def setUp(self):
        self.now=0.;self.link=Link();self.link.clock=lambda:self.now
        self.session=EyeSession(self.link,response_profile='revision')
        self.session.state=SessionState.STREAMING
        self.workflow=CalibrationWorkflow(self.session)
    def ack(self,command,status=0,payload=b''):
        self.session.calibration.accept(CalibrationReply(command.message_id,command.opcode,status,payload))
        return self.workflow.advance()
    def test_acknowledged_multi_point_compute_and_stop(self):
        w=self.workflow;self.assertEqual(self.link.commands,[])
        with self.assertRaises(RuntimeError):w.collect((0,0,1))
        start=w.start();self.assertEqual(w.state,WorkflowState.STARTING)
        self.assertIsNone(w.advance());self.assertTrue(self.ack(start).accepted)
        empty=w.compute();self.assertFalse(self.ack(empty,7).accepted)
        first=w.collect((0.,0.,1.),eyes=1)
        self.assertFalse(self.ack(first,7).accepted);self.assertFalse(w.points)
        first=w.collect((0.,0.,1.),eyes=1);self.ack(first)
        second=w.collect((.5,.5,1.),eyes=2);self.ack(second)
        self.assertEqual([p.eyes for p in w.points],[1,2])
        compute=w.compute(per_eye_results=True)
        result=self.ack(compute,payload=b'\x02'+struct.pack('>II',4,3))
        self.assertEqual(result.result.per_eye_result,3)
        self.assertEqual(w.state,WorkflowState.COMPUTED)
        stop=w.stop();self.ack(stop)
        self.assertEqual(w.state,WorkflowState.COMPLETE)
    def test_timeout_and_disconnect_do_not_reissue_or_assume_outcome(self):
        w=self.workflow;w.start();self.now=31
        self.assertTrue(self.session.calibration.expire());self.assertIsNone(w.advance())
        self.assertEqual(w.state,WorkflowState.UNCERTAIN);self.assertEqual(len(self.link.commands),1)
        with self.assertRaises(RuntimeError):w.start()
    def test_cancellation_and_rejected_stop_are_distinct(self):
        w=self.workflow;self.ack(w.start());stop=w.stop()
        self.ack(stop,5);self.assertEqual(w.state,WorkflowState.COLLECTING)
        self.ack(w.stop());self.assertEqual(w.state,WorkflowState.CANCELLED)
    def test_already_inactive_stop_ends_workflow_without_confirming_compute(self):
        w = self.workflow
        self.ack(w.start())
        self.ack(w.compute())
        update = self.ack(w.stop(), 0x20000508)
        self.assertFalse(update.accepted)
        self.assertEqual(update.htc_error, 1026)
        self.assertEqual(w.state, WorkflowState.CANCELLED)
        self.assertEqual(self.session.calibration.state, CalibrationState.IDLE)

    def test_refine_after_compute_invalidates_previous_result(self):
        w=self.workflow;self.ack(w.start());self.ack(w.collect((0,0,1)))
        self.ack(w.compute());self.assertIsNotNone(w.compute_result)
        self.ack(w.collect((1,0,1)));self.assertIsNone(w.compute_result)
        self.assertEqual(w.state,WorkflowState.COLLECTING)

    def test_compute_and_apply_uses_one_source_combined_command(self):
        w=self.workflow;self.ack(w.start());self.ack(w.collect((0,0,1)))
        before=len(self.link.commands);command=w.compute_and_apply()
        self.assertEqual(command.opcode,1070)
        self.assertEqual(len(self.link.commands),before+1)
        self.ack(command);self.assertEqual(w.state,WorkflowState.COMPUTED)

    def test_clear_changes_point_history_only_after_accepted_reply(self):
        w=self.workflow
        with self.assertRaises(RuntimeError):w.clear()
        self.ack(w.start());self.ack(w.collect((0,0,1)));self.ack(w.compute())
        clear=w.clear();self.ack(clear,status=5)
        self.assertEqual(w.state,WorkflowState.COMPUTED);self.assertEqual(len(w.points),1);self.assertIsNotNone(w.compute_result)
        clear=w.clear();self.ack(clear)
        self.assertEqual(w.state,WorkflowState.COLLECTING);self.assertFalse(w.points);self.assertIsNone(w.compute_result)
        empty=w.compute();self.ack(empty,7)

    def test_discard_waits_for_ack_and_keeps_conservative_point_history(self):
        w=self.workflow;self.ack(w.start());self.ack(w.collect((.2,.4),eyes=3));self.ack(w.compute())
        request=w.discard((.2,.4),eyes=1);self.assertEqual(request.opcode,1080)
        self.ack(request,5)
        self.assertEqual(w.state,WorkflowState.COMPUTED);self.assertTrue(w.point_inventory_known)
        self.assertEqual(len(w.points),1);self.assertFalse(w.discards)
        request=w.discard((.2,.4),eyes=1);self.ack(request)
        self.assertEqual(w.state,WorkflowState.COLLECTING);self.assertFalse(w.point_inventory_known)
        self.assertEqual(len(w.points),1);self.assertEqual(w.discards[0].eyes,1);self.assertIsNone(w.compute_result)
        request=w.discard((0,0,1),eyes=3);self.assertEqual(request.opcode,1081);self.ack(request)
        self.ack(w.clear());self.assertFalse(w.discards);self.assertTrue(w.point_inventory_known)

    def test_real_broker_routes_fragmented_workflow_acknowledgments(self):
        from sranipal_linux.tobii_link import ServiceLink
        from test_eye_service_integration import FakeTransport,inner,envelope
        transport=FakeTransport();link=ServiceLink(transport,platform_channel=0,clock=lambda:self.now)
        link.open_platform_channel(1)
        session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        workflow=CalibrationWorkflow(session)
        def acknowledge(command,status=0):
            raw=bytearray(inner(0x52,command.message_id,command.opcode))
            struct.pack_into('>I',raw,16,status)
            transport.reads.extend([envelope(raw[:5]),envelope(raw[5:])])
            session.poll(1);self.assertIsNone(workflow.advance())
            session.poll(1);return workflow.advance()
        self.assertTrue(acknowledge(workflow.start()).accepted)
        self.assertTrue(acknowledge(workflow.collect((.2,.3,1))).accepted)
        self.assertTrue(acknowledge(workflow.compute()).accepted)
        self.assertTrue(acknowledge(workflow.stop()).accepted)
        self.assertEqual(workflow.state,WorkflowState.COMPLETE)
        session.close()

    def test_replaced_collection_is_reported_uncertain_without_recollecting(self):
        w = self.workflow
        self.ack(w.start())
        expected = w.collect((0.,0.,1.))
        self.session.calibration.accept(CalibrationReply(expected.message_id, expected.opcode, 0))
        replacement = self.session.calibrate('collect', (.1,0.,1.))
        self.assertIsNone(w.advance())
        self.assertEqual(w.state, WorkflowState.UNCERTAIN)
        self.assertEqual(w.points, [])
        self.assertEqual(self.session.calibration.pending.command, replacement)
        self.assertEqual(len(self.link.commands), 3)
