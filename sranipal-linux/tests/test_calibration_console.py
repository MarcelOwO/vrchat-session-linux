import io
import os
import struct
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from sranipal_linux.calibration_console import CalibrationConsole
from sranipal_linux.calibration_workflow import WorkflowState
from sranipal_linux.eye_service import EyeService,EyeServiceState
from sranipal_linux.eye_session import EyeSession,SessionState
from sranipal_linux.tobii_link import ServiceLink
from test_eye_service_integration import FakeTransport,envelope,inner

class CalibrationConsoleTests(unittest.TestCase):
    def test_source_errors_reach_console_for_workflow_and_lens_configuration(self):
        self.console.command('start');self.acknowledge()
        self.console.command('discard .2 .3 eyes=3');self.acknowledge(status=0x20000508)
        self.assertIn('SRanipal command error: 1026',self.out.getvalue())
        self.out.seek(0);self.out.truncate()
        self.console.command('stop');self.acknowledge()
        self.assertNotIn('SRanipal command error',self.out.getvalue())
        maintenance=self.service.maintenance()
        maintenance.set_lens_configuration((0,0,0),(0,0,0));self.acknowledge(status=0x20000508)
        self.assertEqual(maintenance.last_update.htc_error,1)
        self.assertIn('SRanipal command error: 1',self.out.getvalue())

    def setUp(self):
        self.transport=FakeTransport();clock=lambda:10.
        link=ServiceLink(self.transport,platform_channel=0,clock=clock);link.open_platform_channel(20)
        self.session=EyeSession(link,response_profile='revision',streams=(0x505,))
        self.session.state=SessionState.STREAMING;self.session.subscribed=[0x505]
        self.session.unit_info={'serial':'test-serial'}
        self.service=EyeService(self.session,clock_method='ctrl1',association='latest-image',sync_interval=5,
                                clock=clock,clock_ns=lambda:10000000000,pipeline=object(),publisher=lambda _:None)
        self.service.state=EyeServiceState.STREAMING;self.service.next_sync=20
        self.out=io.StringIO();self.console=CalibrationConsole(self.service,self.out)
        self.addCleanup(self.service.close)

    def acknowledge(self,payload=b'',status=0):
        command=self.session.calibration.pending.command
        raw=bytearray(inner(0x52,command.message_id,command.opcode,payload));struct.pack_into('>I',raw,16,status)
        self.transport.reads.append(envelope(raw))
        self.service.step(20);self.console.report()

    def test_rejected_start_allows_maintenance_and_explicit_retry(self):
        self.console.command('start')
        first=self.session.calibration.pending.command
        self.acknowledge(status=7)
        self.assertIn('Calibration start: rejected',self.out.getvalue())
        self.assertEqual(len(self.transport.writes),1)
        self.assertIsNotNone(self.service.maintenance())
        self.console.command('start')
        self.console.report()
        self.assertEqual(self.out.getvalue().count("Calibration start: rejected"),1)
        retry=self.session.calibration.pending.command
        self.assertEqual(retry.opcode,first.opcode)
        self.assertNotEqual(retry.message_id,first.message_id)
        self.acknowledge()
        self.console.command('point 0 1 eyes=3')
        self.assertEqual(self.session.calibration.pending.operation,'collect')

    def test_overlapping_request_preserves_original_acknowledgment(self):
        from sranipal_linux.eye_session import EyeSessionError
        self.console.command('start')
        pending=self.session.calibration.pending
        with self.assertRaises(EyeSessionError):
            self.session.calibrate('clear')
        self.assertIs(self.session.calibration.pending,pending)
        self.assertEqual(len(self.transport.writes),1)
        self.acknowledge()
        self.assertIn('Calibration start: accepted',self.out.getvalue())

    def test_archive_round_trip_and_identity_validation(self):
        from sranipal_linux.calibration_results import CalibrationArchive
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'snapshot file.json'
            self.console.command(f'retrieve "{path}"')
            blob=b'test calibration'
            self.acknowledge(b'\x15'+struct.pack('>II',len(blob)+4,len(blob))+blob)
            self.assertEqual(CalibrationArchive.load(path,device_identity='test-serial').blob,blob)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.console.command(f'apply "{path}"');self.assertEqual(self.session.calibration.pending.operation,'apply')
            self.acknowledge();self.assertIn('Calibration apply: accepted',self.out.getvalue())
            writes=len(self.transport.writes);self.session.unit_info={'serial':'different'}
            self.console.command(f'apply "{path}"');self.assertEqual(len(self.transport.writes),writes)
            self.console.command('start');self.acknowledge()
            self.console.command('clear');self.assertEqual(self.session.calibration.pending.operation,'clear')
            self.acknowledge(status=5);self.assertIn('Calibration clear: rejected',self.out.getvalue())

    def test_failed_archive_write_does_not_stop_streaming(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'snapshot.json'
            self.console.command(f'retrieve {path}')
            path.write_text('another process won the race')
            self.acknowledge(b'\x15'+struct.pack('>II',5,1)+b'x')
            self.assertEqual(path.read_text(),'another process won the race')
            self.assertEqual(self.service.state,EyeServiceState.STREAMING)
            self.assertIn('Archive storage failed',self.out.getvalue())

    def test_read_timeout_allows_console_to_start_without_reconciliation(self):
        from sranipal_linux.calibration import CalibrationState
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'snapshot.json'
            self.console.command(f'retrieve "{path}"')
            self.session.link.broker.clock = lambda: 100.
            self.service.step(20)
            self.console.report()
            self.assertIn('Calibration profile retrieval timed out', self.out.getvalue())
            self.assertNotIn('device state requires reconciliation', self.out.getvalue())
            self.assertIs(self.session.calibration.state, CalibrationState.IDLE)
            self.assertFalse(path.exists())
            self.console.command('start')
            self.acknowledge()
            self.assertIs(self.session.calibration.state, CalibrationState.ACTIVE)

    def test_interrupted_maintenance_marks_outcome_uncertain(self):
        maintenance=self.service.maintenance()
        maintenance.set_lens_configuration((0,0,0),(0,0,0))
        self.service.close();self.console.report()
        self.assertTrue(maintenance.uncertain)
        self.assertIn('maintenance outcome is uncertain',self.out.getvalue())

    def test_lens_configuration_through_service_broker(self):
        maintenance=self.service.maintenance()
        command=maintenance.set_lens_configuration((1,2,3),(4,5,6))
        self.assertEqual(command.opcode,1470)
        self.acknowledge()
        self.assertTrue(maintenance.last_update.accepted)
        self.assertEqual(maintenance.last_update.operation,'set_lens_configuration')

    def test_ipd_transform_reaches_lens_configuration_request(self):
        from sranipal_linux.tobii_commands import lens_vectors_from_ipd,lens_configuration
        maintenance=self.service.maintenance()
        with self.assertRaises(ValueError):maintenance.set_ipd(float('nan'))
        self.assertFalse(self.transport.writes)
        command=maintenance.set_ipd(.064)
        self.assertEqual(command.encode(),lens_configuration(command.message_id,*lens_vectors_from_ipd(.064)).encode())
        self.acknowledge();self.assertTrue(maintenance.last_update.accepted)

    def test_openvr_ipd_outcomes_use_original_fallback_and_live_value(self):
        from sranipal_linux.openvr_ipd import select_ipd_meters,DEFAULT_IPD_METERS
        from sranipal_linux.tobii_commands import lens_vectors_from_ipd,lens_configuration
        self.assertEqual(select_ipd_meters(None,system_available=False,property_error=None),DEFAULT_IPD_METERS)
        self.assertEqual(select_ipd_meters(999,system_available=True,property_error=1),DEFAULT_IPD_METERS)
        maintenance=self.service.maintenance()
        command=maintenance.set_openvr_ipd(.065,system_available=True,property_error=0)
        self.assertEqual(command.encode(),lens_configuration(command.message_id,*lens_vectors_from_ipd(.065)).encode())
        self.acknowledge()
        with self.assertRaises(ValueError):maintenance.set_openvr_ipd(float('nan'),system_available=True,property_error=0)

    def test_console_explicit_openvr_request_reaches_lens_command(self):
        from sranipal_linux.openvr_ipd import OpenVRIPDReading
        reading=OpenVRIPDReading(.065,True,0)
        with patch('sranipal_linux.openvr_ipd.query_openvr_ipd',return_value=reading) as query:
            self.console.command('ipd-openvr /tmp/example.so')
        query.assert_called_once_with('/tmp/example.so')
        self.assertEqual(self.session.calibration.pending.command.opcode,1470)
        self.assertIn('OpenVR IPD selected',self.out.getvalue())
        self.acknowledge()

    def test_console_drives_explicit_workflow_without_implicit_commands(self):
        self.console.command('point 0 1 eyes=3');self.assertFalse(self.transport.writes)
        self.console.command('start');self.assertEqual(len(self.transport.writes),1);self.acknowledge()
        self.console.command('point 0 1 eyes=4');self.assertEqual(len(self.transport.writes),1)
        self.console.command('point 0 1 eyes=3');self.acknowledge()
        self.console.command('compute-eyes')
        command=self.session.calibration.pending.command
        self.assertEqual(command.opcode,1071)
        self.assertIn('awaiting acknowledgment',self.out.getvalue())
        self.assertIn('Calibration start: accepted',self.out.getvalue())
        self.acknowledge(b'\x02'+struct.pack('>II',4,0xffffffff))
        self.assertIn('Per-eye result (uninterpreted): 4294967295',self.out.getvalue())
        self.assertIn('Platform result value (meaning unknown): 3',self.out.getvalue())

    def test_binocular_point_can_request_the_device_eye_result(self):
        self.console.command('start')
        self.acknowledge()
        self.console.command('point-eyes 0 1 2 eyes=3')
        self.assertIsNone(self.session.calibration.pending)
        self.console.command('point-eyes 0 1 eyes=3')
        self.assertEqual(self.session.calibration.pending.command.opcode, 1032)
        self.acknowledge(struct.pack('>BII', 2, 4, 2))
        self.assertIn('Per-eye result (uninterpreted): 2', self.out.getvalue())

    def test_console_compute_apply_sends_single_combined_request(self):
        self.console.command('start');self.acknowledge()
        self.console.command('point 0 1 2 eyes=3');self.acknowledge()
        count=len(self.transport.writes)
        self.console.command('compute-apply')
        self.assertEqual(self.session.calibration.pending.command.opcode,1070)
        self.assertEqual(len(self.transport.writes),count+1)
        self.acknowledge();self.assertEqual(self.console.workflow.state,WorkflowState.COMPUTED)

    def test_console_discard_routes_command_and_reports_ack(self):
        self.console.command('start');self.acknowledge()
        self.console.command('point .2 .3 1 eyes=3');self.acknowledge()
        self.console.command('discard .2 .3 1 eyes=2')
        self.assertEqual(self.session.calibration.pending.command.opcode,1081)
        self.acknowledge();self.assertFalse(self.console.workflow.point_inventory_known)
        self.assertIn('Calibration discard: accepted',self.out.getvalue())

    def test_nonblocking_partial_lines_and_end_of_input(self):
        read_fd,write_fd=os.pipe();self.addCleanup(os.close,read_fd);self.addCleanup(os.close,write_fd)
        self.console.poll_input(read_fd);self.assertFalse(self.transport.writes)
        os.write(write_fd,b'sta');self.console.poll_input(read_fd);self.assertFalse(self.transport.writes)
        os.write(write_fd,b'rt\n');self.console.poll_input(read_fd)
        self.assertEqual(len(self.transport.writes),1)
        self.assertEqual(self.console.workflow.state,WorkflowState.STARTING)

    def test_oversized_partial_command_is_not_executed(self):
        read_fd,write_fd=os.pipe();self.addCleanup(os.close,read_fd);self.addCleanup(os.close,write_fd)
        os.write(write_fd,b'x'*4096);self.console.poll_input(read_fd)
        os.write(write_fd,b'start\n');self.console.poll_input(read_fd)
        self.assertFalse(self.transport.writes)
        self.assertIn('exceeds 4096',self.out.getvalue())

    def test_query_then_reconcile_active_after_collection_timeout(self):
        from test_tracker_state import field
        from sranipal_linux.calibration import CalibrationState
        self.console.command('start')
        self.acknowledge()
        self.console.command('point 0 0 1 eyes=3')
        self.console.command('reconcile active')
        self.assertIn('outstanding device request', self.out.getvalue())
        self.session.link.broker.clock = lambda: 100.
        self.service.step(20)
        self.assertEqual(self.console.workflow.state, WorkflowState.UNCERTAIN)
        self.console.command('query-state')
        identity, opcode = self.session.tracker_state_pending
        self.transport.reads.append(envelope(inner(0x52, identity, opcode, field(8, 'true'))))
        self.service.step(20)
        self.console.report()
        self.assertIn('Reported calibration state: active', self.out.getvalue())
        self.assertEqual(self.session.calibration.state, CalibrationState.UNCERTAIN)
        writes = len(self.transport.writes)
        self.console.command('reconcile active')
        self.assertEqual(len(self.transport.writes), writes)
        self.assertEqual(self.console.workflow.state, WorkflowState.COLLECTING)
        self.assertFalse(self.console.workflow.point_inventory_known)
        self.console.command('stop')
        self.acknowledge()
        self.assertEqual(self.session.calibration.state, CalibrationState.IDLE)

    def test_reconcile_inactive_after_interrupted_maintenance(self):
        self.service.maintenance().set_ipd(.064)
        self.session.link.broker.clock = lambda: 100.
        self.service.step(20)
        self.assertTrue(self.service.calibration_maintenance.uncertain)
        before = len(self.transport.writes)
        self.console.command('reconcile inactive')
        self.assertEqual(len(self.transport.writes), before)
        self.assertIsNone(self.service.calibration_maintenance)
        self.console.command('start')
        self.acknowledge()
        self.assertEqual(self.console.workflow.state, WorkflowState.COLLECTING)
        self.console.command('reconcile inactive')
        self.assertIn('No matching uncertain calibration', self.out.getvalue())
        self.assertEqual(self.console.workflow.state, WorkflowState.COLLECTING)
