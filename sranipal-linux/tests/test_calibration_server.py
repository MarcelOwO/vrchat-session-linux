import errno
import ctypes
import os
import socket
import struct
import tempfile
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from pathlib import Path
from unittest.mock import patch
from sranipal_linux.calibration_control import CalibrationControl
from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
from sranipal_linux.calibration_server import CalibrationServer
from test_calibration_dispatcher import Session

class CalibrationServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.session=Session();self.box=CalibrationDispatcher(self.session)
        self.server=CalibrationServer(CalibrationControl(self.box),directory=self.tmp.name)
        try:self.server.start()
        except PermissionError as error:
            if error.errno==errno.EPERM:self.skipTest('Sandbox denies Unix sockets')
            raise
        self.addCleanup(self.server.close)

    def call(self,operation,handle=0,command=0,point=(0.,0.,0.),magic=b'SRCALIB1'):
        data=struct.pack('<8sIii3f',magic,operation,handle,command,*point)
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
            client.connect(str(self.server.path));client.sendall(data)
            reply=bytearray()
            while len(reply)<20:
                part=client.recv(20-len(reply))
                if not part:raise AssertionError('Truncated response')
                reply.extend(part)
        return struct.unpack('<iiIii',reply)

    def test_round_trip_retains_result_and_rejects_stale_handle(self):
        status,handle,*_=self.call(1);self.assertEqual(status,0)
        self.assertEqual(self.call(4,handle+1)[0],1025)
        self.assertEqual(self.call(3,handle,8)[0],0)
        self.assertEqual(self.call(4,handle)[0],13)
        self.box.advance();self.session.reply();self.box.advance()
        reply=self.call(4,handle);self.assertEqual((reply[0],reply[3],reply[4]),(0,0,1))
        self.assertEqual(self.call(4,handle),reply)
        self.assertEqual(self.call(2,handle)[0],1017)
        self.assertEqual(self.call(3,handle,12)[0],0)
        self.box.advance();self.session.reply();self.box.advance()
        self.assertEqual(self.call(2,handle)[0],0)
        self.assertEqual(self.call(4,handle)[0],-2)
        self.assertEqual(self.call(1,magic=b'BADMAGIC')[0],1)

    def test_release_after_inactive_stop_requires_the_same_retained_result(self):
        from sranipal_linux.calibration_client import CalibrationClient, CalibrationRejected
        from sranipal_linux.tobii_status import PROTOCOL_STATE_ERROR

        client = CalibrationClient(directory=self.tmp.name)
        for consume in (True, False):
            with self.subTest(consume=consume):
                handle = client.initial()
                client.send(handle, 8)
                self.box.advance()
                self.session.reply()
                self.box.advance()
                self.assertEqual(client.result(handle).htc_status, 0)
                stop_request = client.send(handle, 12)
                self.box.advance()
                self.session.reply(PROTOCOL_STATE_ERROR)
                self.box.advance()
                self.assertEqual(client.result(handle, consume=consume).htc_status, 1026)
                with self.assertRaises(CalibrationRejected) as caught:
                    client.release_after_inactive_stop(handle, stop_request - 1)
                self.assertEqual(caught.exception.status, 1017)
                if consume:
                    with self.assertRaises(CalibrationRejected) as caught:
                        client.release_after_inactive_stop(handle, stop_request)
                    self.assertEqual(caught.exception.status, 1017)
                    client.release(handle)
                else:
                    client.release_after_inactive_stop(handle, stop_request)
                with self.assertRaises(CalibrationRejected):
                    client.result(handle)

    def test_native_initial_recovers_handle_after_server_drops_its_reply(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        from unittest.mock import patch
        native = ctypes.CDLL(library)
        handle = ctypes.c_int32()
        serve = self.server._handle
        operations = []
        def handle_connection(peer):
            operation = struct.unpack('<I',peer.recv(12,socket.MSG_PEEK|socket.MSG_WAITALL)[8:])[0]
            operations.append(operation)
            if len(operations)==1:
                class DropReply:
                    def __getattr__(self,name):return getattr(peer,name)
                    def sendall(self,reply):pass
                serve(DropReply())
            else:
                serve(peer)
        with patch.object(self.server,'_handle',side_effect=handle_connection), patch.dict(
            os.environ,SRANIPAL_LINUX_FRAME_DIR=self.tmp.name,SRANIPAL_LINUX_EYE_ENABLED='1'
        ):
            self.assertEqual(native.EyeCalibration_Initial(ctypes.byref(handle)),0)
            self.assertGreater(handle.value,0)
            self.assertEqual(native.EyeCalibration_Release(handle),0)
        self.assertEqual(operations,[1,12,2])
        self.assertEqual(self.session.calls,[])

    def test_socket_cleanup(self):
        path=Path(self.tmp.name)/'eye-calibration.sock'
        self.assertTrue(path.exists());self.server.close();self.assertFalse(path.exists())

    def test_profile_restore_via_client_waits_for_followup(self):
        from sranipal_linux.windows_calibration_profile import WindowsCalibrationProfile
        raw=struct.pack('<I',1)+b'\x01'+struct.pack('<I',7)+struct.pack('<I',42)+b'abc'
        profile=WindowsCalibrationProfile.decode(raw,device_identity='device-1')
        self.session.device_calibration_profile_id=8
        self.box.set_stop_restore_profile(profile)
        handle=self.call(1)[1];self.assertEqual(self.call(3,handle,8)[0],0)
        self.box.advance();self.session.reply();self.box.advance();self.assertEqual(self.call(5,handle)[3],0)
        self.assertEqual(self.call(3,handle,12)[0],0)
        self.box.advance();self.session.reply();self.box.advance()
        self.assertEqual(self.call(4,handle)[0],13)
        self.assertEqual(self.session.calls[-1],('apply',(b'abc',)))
        self.session.reply();self.box.advance()
        self.assertEqual(self.call(5,handle)[3],0)
        self.assertEqual(self.call(2,handle)[0],0)

    def test_native_calibration_without_a_listening_service(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        lib = ctypes.CDLL(library)
        self.server.close()
        with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=self.tmp.name, SRANIPAL_LINUX_EYE_ENABLED='1'):
            for stale in (False, True):
                with self.subTest(stale_socket=stale):
                    if stale:
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as abandoned:
                            abandoned.bind(str(self.server.path))
                    handle = ctypes.c_int32(-1)
                    self.assertEqual(lib.EyeCalibration_Initial(ctypes.byref(handle)), 1025)
                    self.assertEqual(handle.value, -1)
                    error = ctypes.c_int32(77)
                    self.assertEqual(lib.EyeCalibration_GetLastCommandError(1, ctypes.byref(error)), 1)
                    self.assertEqual(error.value, 77)

    def test_native_calibration_exports_through_control_socket(self):
        self.check_native_calibration()

    def test_native_calibration_exports_through_hosted_eye_camera(self):
        from types import SimpleNamespace
        from sranipal_linux.runtime_host import RuntimeHost
        library = os.environ.get("SRANIPAL_TEST_LIBRARY")
        if not library:self.skipTest("native SDK test library not selected")
        self.server.close()
        service = SimpleNamespace(state=SimpleNamespace(value="streaming"),
                                  calibration_control=self.server.control)
        host = RuntimeHost(service)
        master, _ = host.start(0, 0)
        self.addCleanup(host.close)
        lib = ctypes.CDLL(library)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(master), SRANIPAL_LINUX_EYE_ENABLED="1"):
            self.assertEqual(lib.Initial(2, None), 0)
            self.addCleanup(lib.Release, 2)
            self.check_native_calibration()

    def check_native_calibration(self):
        path=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not path:self.skipTest('native SDK test library not selected')
        lib=ctypes.CDLL(path)
        lib.EyeCalibration_Initial.argtypes=[ctypes.POINTER(ctypes.c_int32)]
        lib.EyeCalibration_Release.argtypes=[ctypes.c_int32]
        lib.EyeCalibration_SendCommand.argtypes=[ctypes.c_int32,ctypes.c_int32,ctypes.c_void_p,ctypes.c_int32]
        lib.EyeCalibration_GetLastCommandError.argtypes=[ctypes.c_int32,ctypes.POINTER(ctypes.c_int32)]
        lib.EyeCalibration_GetLastCommandError.restype=ctypes.c_uint8
        handle=ctypes.c_int32(-1);error=ctypes.c_int32(-1)
        with patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':self.tmp.name}):
            self.assertEqual(lib.EyeCalibration_Initial(ctypes.byref(handle)),0)
            self.assertGreater(handle.value,0)
            self.assertEqual(lib.EyeCalibration_Release(handle.value+1),1025)
            self.assertEqual(lib.EyeCalibration_GetLastCommandError(handle.value+1,ctypes.byref(error)),1)
            self.assertEqual(error.value,1025)
            self.assertEqual(lib.EyeCalibration_SendCommand(handle,8,None,0),0)
            self.assertEqual(lib.EyeCalibration_GetLastCommandError(handle,ctypes.byref(error)),0)
            self.assertEqual(error.value,13)
            self.box.advance();self.session.reply();self.box.advance()
            self.assertEqual(lib.EyeCalibration_GetLastCommandError(handle,ctypes.byref(error)),1)
            self.assertEqual(error.value,0)
            self.assertEqual(lib.EyeCalibration_GetLastCommandError(handle,ctypes.byref(error)),0)
            self.assertEqual(error.value,13)
            values=(ctypes.c_float*3)(.1,.2,.3)
            self.assertEqual(lib.EyeCalibration_SendCommand(handle,10,values,8),1)
            self.assertEqual(lib.EyeCalibration_SendCommand(handle,10,values,12),0)
            self.box.advance();self.session.reply(0x20000508);self.box.advance()
            self.assertEqual(lib.EyeCalibration_GetLastCommandError(handle,ctypes.byref(error)),1)
            self.assertEqual(error.value,1026)
            self.assertEqual(lib.EyeCalibration_SendCommand(handle,12,None,0),0)
            self.box.advance();self.session.reply();self.box.advance()
            self.assertEqual(lib.EyeCalibration_GetLastCommandError(handle,ctypes.byref(error)),1)
            self.assertEqual(error.value,319)  # Stop follow-up is unresolved.
            self.assertEqual(lib.EyeCalibration_Release(handle),0)
            self.assertEqual(lib.EyeCalibration_Release(handle),-2)

    def test_snapshot_via_hosted_client_preserves_previous_archive_on_id_change(self):
        from sranipal_linux.calibration import CalibrationReply
        from sranipal_linux.calibration_client import CalibrationClient
        from sranipal_linux.calibration_results import CalibrationArchive
        from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
        client = CalibrationClient(directory=self.tmp.name)
        handle = client.initial()
        self.session.device_calibration_profile_id = 42
        self.session.calibration_profile_generation = 1
        with patch.dict(os.environ, XDG_STATE_HOME=self.tmp.name):
            path = LocalCalibrationProfile.for_device('device-1').path
            for blob, outcome in ((b'abc', 'acknowledged'), (b'xyz', 'rejected')):
                request = client.save_local(handle)
                self.box.advance()
                self.assertIsNone(client.result(handle))
                cmd = self.session.calibration.pending.command
                self.assertEqual(cmd.opcode, 1100)
                if outcome == 'rejected':
                    self.session.calibration_profile_generation += 1
                payload = b'\x15' + struct.pack('>II', 7, 3) + blob
                self.session.calibration.accept(CalibrationReply(cmd.message_id, cmd.opcode, 0, payload))
                self.box.advance()
                result = client.result(handle)
                self.assertEqual((result.request_id, result.outcome, result.raw_status), (request, outcome, 0))
                self.assertEqual(CalibrationArchive.load_bound(path), CalibrationArchive('device-1', b'abc', 42))
            self.assertFalse(self.server.control.retire_on_disconnect())

    def test_restore_local_after_restart_uses_current_profile_id_and_serial(self):
        from sranipal_linux.calibration_client import CalibrationClient
        from sranipal_linux.calibration_results import CalibrationArchive
        from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
        client = CalibrationClient(directory=self.tmp.name)
        handle = client.initial()
        with patch.dict(os.environ, XDG_STATE_HOME=self.tmp.name):
            profile = LocalCalibrationProfile.for_device('device-1')
            profile.path.parent.mkdir(parents=True)
            for serial, saved, current, outcome in (
                    ('wrong', 42, 1, 'rejected'), ('device-1', 42, None, 'rejected'),
                    ('device-1', 0, 1, 'unchanged'), ('device-1', 42, 42, 'unchanged'),
                    ('device-1', 42, 1, 'acknowledged')):
                with self.subTest(serial=serial, saved=saved, current=current):
                    CalibrationArchive(serial, b'profile', saved).save(profile.path, replace=True)
                    self.session.device_calibration_profile_id = current
                    if outcome == 'acknowledged':
                        self.session.device_calibration_active = True
                        client.restore_local(handle)
                        self.box.advance()
                        self.assertEqual(client.result(handle).outcome, 'rejected')
                        self.assertEqual(self.session.calls, [])
                        self.session.device_calibration_active = False
                    request = client.restore_local(handle)
                    self.box.advance()
                    if outcome == 'acknowledged':
                        self.assertIsNone(client.result(handle))
                        self.assertEqual(self.session.calls, [('apply', (b'profile',))])
                        self.session.reply()
                        self.box.advance()
                    else:
                        self.assertEqual(self.session.calls, [])
                    result = client.result(handle)
                    self.assertEqual((result.request_id, result.outcome), (request, outcome))
                    self.assertEqual(result.raw_status, 0 if outcome == 'acknowledged' else None)
            self.assertFalse(self.server.control.retire_on_disconnect())

    def test_disconnect_during_local_profile_apply_keeps_outcome_uncertain(self):
        from sranipal_linux.calibration_client import CalibrationClient
        from sranipal_linux.calibration_results import CalibrationArchive
        from sranipal_linux.local_calibration_profile import LocalCalibrationProfile
        client = CalibrationClient(directory=self.tmp.name)
        handle = client.initial()
        self.session.device_calibration_profile_id = 1
        with patch.dict(os.environ, XDG_STATE_HOME=self.tmp.name):
            profile = LocalCalibrationProfile.for_device('device-1')
            profile.path.parent.mkdir(parents=True)
            CalibrationArchive('device-1', b'profile', 42).save(profile.path)
            client.restore_local(handle)
            self.box.advance()
            self.assertEqual(self.session.calls, [('apply', (b'profile',))])
            self.assertTrue(self.server.control.retire_on_disconnect())

    def test_saved_calibration_survives_service_restart(self):
        from sranipal_linux.calibration import CalibrationReply
        from sranipal_linux.calibration_client import CalibrationClient
        client = CalibrationClient(directory=self.tmp.name)
        with patch.dict(os.environ, XDG_STATE_HOME=self.tmp.name):
            self.session.device_calibration_profile_id = 42
            handle = client.initial()
            client.save_local(handle)
            self.box.advance()
            cmd = self.session.calibration.pending.command
            blob = b'saved by service'
            payload = b'\x15' + struct.pack('>II', len(blob)+4, len(blob)) + blob
            self.session.calibration.accept(CalibrationReply(cmd.message_id, cmd.opcode, 0, payload))
            self.box.advance()
            self.assertEqual(client.result(handle).outcome, 'acknowledged')
            client.release(handle)
            self.server.close()

            restarted = Session()
            restarted.device_calibration_profile_id = 0
            box = CalibrationDispatcher(restarted)
            with CalibrationServer(CalibrationControl(box), directory=self.tmp.name):
                handle = client.initial()
                request = client.restore_local(handle)
                box.advance()
                self.assertEqual(restarted.calls, [('apply', (blob,))])
                restarted.reply()
                box.advance()
                result = client.result(handle)
                self.assertEqual((result.request_id, result.outcome, result.raw_status), (request, 'acknowledged', 0))
                client.release(handle)
