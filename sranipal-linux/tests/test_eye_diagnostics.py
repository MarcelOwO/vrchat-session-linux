import socket
import tempfile
import unittest
from pathlib import Path
from sranipal_linux.eye_diagnostics import read_status
from sranipal_linux.eye_service import EyeService
from test_eye_service import FakeSession,Pipeline
from test_eye_runtime import pair,sample,packet

class DiagnosticsTests(unittest.TestCase):
    def test_restart_recovers_eye_and_facial_sockets_after_process_exit(self):
        import subprocess
        import sys
        from sranipal_linux.eye_diagnostics import EyeDiagnosticsServer
        from sranipal_linux.lip_diagnostics import FacialDiagnosticsServer
        child = """
import os,sys
from sranipal_linux.eye_diagnostics import EyeDiagnosticsServer
from sranipal_linux.lip_diagnostics import FacialDiagnosticsServer
for server in (EyeDiagnosticsServer, FacialDiagnosticsServer):
    server(directory=sys.argv[1]).start()
os._exit(0)
"""
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run([sys.executable, '-c', child, directory], check=True, timeout=10)
            for module, factory in (('eye', EyeDiagnosticsServer), ('face', FacialDiagnosticsServer)):
                with self.subTest(module=module), factory(directory=directory) as recovered:
                    recovered._publish_snapshot({'schema':1,'module':module})
                    with self.assertRaises(BlockingIOError):
                        factory(directory=directory).start()
                    self.assertEqual(read_status(directory=directory,module=module)['module'], module)

    def test_unrecorded_bound_socket_survives_startup(self):
        from sranipal_linux.eye_diagnostics import EyeDiagnosticsServer
        with tempfile.TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as other:
            server = EyeDiagnosticsServer(directory=directory)
            other.bind(str(server.path))
            with self.assertRaises(OSError):
                server.start()
            other.listen(1)
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(str(server.path))

    def test_snapshots_follow_owner_thread_and_cleanup_after_graceful_shutdown(self):
        with tempfile.TemporaryDirectory() as directory:
            session=FakeSession()
            service=EyeService(session,clock_method='ctrl1',association='matching-frame-id',sync_interval=5,
                               pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:0.,clock_ns=lambda:0)
            service.usb_device_info = {'/fw/fwversion':'test-firmware','/device/serial':'private'}
            session.protocol_version = 0x10007
            from sranipal_linux.ppu_access import PpuState
            session.ppu_state = PpuState(1, 77, 0)
            session.ppu_authorized = True
            session.device_properties = {'tracker_properties': {'integration_type':'VR', 'lot_id':'private'}}
            service.enable_diagnostics(directory=directory)
            try:
                first=read_status(directory=directory)
                self.assertEqual(first['service_state'],'new')
                self.assertEqual(first['usb_device_info'],{'/fw/fwversion':'test-firmware'})
                self.assertEqual(first['protocol_version'],0x10007)
                self.assertEqual(first['ppu_state'],{'enabled':1,'feature_id':77,'access_state':0})
                self.assertTrue(first['ppu_authorized'])
                self.assertEqual(first['tracker_properties'],{'integration_type':'VR'})
                self.assertNotIn('private',str(first))
                self.assertIsNone(first['device_paused'])
                self.assertFalse(first['clock_synchronized'])
                self.assertEqual(first['image_pipeline_frames'],0)
                self.assertIsNone(first['mean_image_pipeline_ms'])
                service.start()
                from sranipal_linux.tracker_state import TrackerState
                session.tracker_state_result=TrackerState(False,((1,'false'),(3,'true'),(8,'true'),(8,'false'),(7,'077')))
                session.device_paused=False;session.power_save_active=True
                session.events=[packet(0x508,pair(1)),packet(0x505,sample(1))]
                service.step(10)
                status=read_status(directory=directory)
                self.assertEqual(status['service_state'],'streaming')
                self.assertTrue(status['clock_synchronized'])
                self.assertEqual(status['frames_published'],1)
                self.assertEqual(status['image_pipeline_frames'],1)
                self.assertGreaterEqual(status['mean_image_pipeline_ms'],0)
                self.assertEqual(status['mean_image_pipeline_ms'],status['last_image_pipeline_ms'])
                self.assertEqual(status['expired_match_samples'],0)
                self.assertIs(status['device_paused'],False)
                self.assertIs(status['power_save_active'],True)
                self.assertEqual(status['tracker_state_numeric'],{'field_id':7,'value':63})
                self.assertEqual(status['queried_tracker_state'],{'power_save_active':False,
                    'device_paused':True,'calibration_active':False})
                self.assertEqual(status['tracker_state_booleans'],[{'field_id':0,'value':None},
                    {'field_id':1,'value':False},{'field_id':2,'value':None},
                    {'field_id':3,'value':True},{'field_id':8,'value':False}])
                session.tracker_state_result=TrackerState(None,((1,'invalid'),))
                service.step(10);invalid=read_status(directory=directory)
                self.assertIsNone(invalid['tracker_state_booleans'])
                self.assertIsNotNone(invalid['tracker_state_boolean_error'])
                self.assertEqual(invalid['service_state'],'streaming')
                service.stop();service.step(10)
                self.assertEqual(read_status(directory=directory)['service_state'],'closed')
            finally:service.close()
            self.assertFalse((Path(directory)/'eye-diagnostics.sock').exists())

    def test_failure_remains_visible_until_close_and_invalid_magic_has_no_response(self):
        with tempfile.TemporaryDirectory() as directory:
            session=FakeSession()
            service=EyeService(session,clock_method='ctrl1',association='matching-frame-id',sync_interval=5,
                               pipeline=Pipeline(),publisher=lambda _:None,clock=lambda:0.,clock_ns=lambda:0)
            service.enable_diagnostics(directory=directory)
            try:
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                    client.settimeout(2);client.connect(str(Path(directory)/'eye-diagnostics.sock'))
                    client.sendall(b'badmagic');self.assertEqual(client.recv(1),b'')
                service.start();session.fail=True
                with self.assertRaises(OSError):service.step(10)
                status=read_status(directory=directory)
                self.assertEqual(status['service_state'],'failed')
                self.assertEqual(status['error_type'],'OSError')
                self.assertNotIn('read failed',str(status))
            finally:service.close()
