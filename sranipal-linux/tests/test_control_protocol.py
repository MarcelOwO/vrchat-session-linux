import struct
import unittest

from sranipal_linux.calibration import CalibrationReply, CalibrationState
from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
from sranipal_linux.calibration_status import htc_error_from_stream_engine
from sranipal_linux.calibration_workflow import CalibrationWorkflow
from sranipal_linux.control_protocol import UnsupportedControlProtocol
from sranipal_linux.eye_session import EyeSession, SessionState
from test_eye_session import Link


def connected(version, state=CalibrationState.ACTIVE):
    session = EyeSession(Link(), response_profile='platform-service')
    session.state = SessionState.STREAMING
    session.protocol_version = version
    session.calibration.state = state
    return session


class ProtocolControlTests(unittest.TestCase):
    def test_requests_at_each_negotiated_version_preserve_state_on_refusal(self):
        cases = (
            (0x10004, 1490, lambda s: s.query_tracker_state()),
            (0x10007, 3170, lambda s: s.query_device_property('enabled_eye')),
            (0x10007, 3160, lambda s: s.set_enabled_eye(1)),
            (0x10004, 1470, lambda s: s.calibrate('set_lens_configuration', (31,0,0), (-31,0,0))),
            (0x10004, 1031, lambda s: s.calibrate('collect', (1,2,3))),
            (0x10004, 1081, lambda s: s.calibrate('discard', (1,2,3))),
            (0x10008, 1071, lambda s: s.calibrate('compute', per_eye_results=True)),
            (0x10008, 1032, lambda s: s.calibrate('collect', (1,2), eyes=2)),
            (0x10008, 1080, lambda s: s.calibrate('discard', (1,2), eyes=2)),
            (0x10000, 1080, lambda s: s.calibrate('discard', (1,2))),
            (0x10000, 1030, lambda s: s.calibrate('collect', (1,2))),
            (0x10000, 1070, lambda s: s.calibrate('compute')),
            (0x10000, 1610, lambda s: s.query_device_property('output_frequency')),
            (0x10000, 1670, lambda s: s.set_advanced_output_frequency(90)),
        )
        for version in range(0x10000, 0x10009):
            for minimum, opcode, issue in cases:
                with self.subTest(opcode=opcode, version=version, minimum=minimum):
                    state = CalibrationState.IDLE if opcode == 1470 else CalibrationState.ACTIVE
                    session = connected(version, state)
                    if version < minimum:
                        with self.assertRaises(UnsupportedControlProtocol):
                            issue(session)
                        self.assertEqual(session.calibration.state, state)
                        self.assertIsNone(session.calibration.pending)
                        self.assertIsNone(session.tracker_state_pending)
                        self.assertIsNone(session.device_property_pending)
                        self.assertEqual(session.link.commands, [])
                        self.assertFalse(session.link.closed)
                    else:
                        self.assertEqual(issue(session).opcode, opcode)
                        self.assertEqual(len(session.link.commands), 1)

    def test_per_eye_collection_returns_raw_and_projected_device_result(self):
        for selector in (1,2,3):
            for value, mapped in ((0,3), (1,1), (2,2), (0xffffffff,3)):
                session = connected(0x10008, CalibrationState.IDLE)
                workflow = CalibrationWorkflow(session)
                start = workflow.start()
                session.calibration.accept(CalibrationReply(start.message_id, start.opcode, 0))
                workflow.advance()
                point = workflow.collect((0.25,0.5), eyes=selector, per_eye_results=True)
                self.assertEqual(point.opcode, 1032)
                self.assertEqual(int.from_bytes(point.payload[-4:], 'big'), selector)
                body = struct.pack('>BII', 2, 4, value)
                session.calibration.accept(CalibrationReply(point.message_id, point.opcode, 0, body))
                result = workflow.advance().result
                self.assertEqual(result.per_eye_result, value)
                self.assertEqual(result.platform_per_eye_result, mapped)
                self.assertEqual(workflow.points[0].eyes, selector)

    def test_original_sdk_reports_unsupported_ipd_and_3d_point_without_a_device_status(self):
        for cmd, payload in ((7, .064), (10, (0.,0.,1.))):
            session = connected(0x10003, CalibrationState.IDLE if cmd == 7 else CalibrationState.ACTIVE)
            dispatcher = CalibrationDispatcher(session)
            dispatcher.submit(cmd, payload)
            dispatcher.advance()
            result = dispatcher.take_result()
            self.assertEqual(result.outcome, 'rejected')
            self.assertIsNone(result.device_status)
            self.assertEqual(result.htc_error, htc_error_from_stream_engine(3))
            self.assertEqual(session.link.commands, [])
