import ctypes as C
import errno
import os
from pathlib import Path
import socket
import struct
import tempfile
import unittest
from unittest.mock import patch
from sranipal_linux.eye_parameter_server import EyeParameterServer
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.gaze_filter import GazeSmoother
from sranipal_linux.frames import EyeDataV2,publish
from sranipal_linux.frames import Verbose
from sranipal_linux.eye_measurements import HtcCallbackSample
from test_eye_runtime import Session,pair,packet

class Parameter(C.Structure):_fields_=[('sensitive_factor',C.c_double)]
class CapturePipeline:
    def process(self,image,measurement,**kwargs):return measurement

class ParameterServerTests(unittest.TestCase):
    def start_server(self):
        server=EyeParameterServer(self.runtime,directory=self.tmp.name)
        try:server.start()
        except PermissionError as error:
            if error.errno==errno.EPERM:self.skipTest('Sandbox denies local Unix sockets')
            raise
        self.addCleanup(server.close)
        return server
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':self.tmp.name});self.env.start();self.addCleanup(self.env.stop)
        self.smoother=GazeSmoother();self.runtime=EyeRuntime(Session(),association='latest-image',pipeline=CapturePipeline(),
            publisher=lambda _:None,gaze_smoother=self.smoother,gaze_clock=lambda:1.)
        self.addCleanup(self.runtime.close)
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        self.native=C.CDLL(library);self.native.Initial.argtypes=[C.c_int32,C.c_void_p]
        self.native.GetEyeParameter.argtypes=[C.POINTER(Parameter)];self.native.SetEyeParameter.argtypes=[Parameter]
        self.native.IsUserNeedCalibration.argtypes=[C.POINTER(C.c_uint8)]
        self.native.Release(0);self.native.Release(2);self.addCleanup(self.native.Release,2)

    def test_native_parameter_calls_apply_to_runtime_and_acknowledge(self):
        result=Parameter(123.)
        self.assertEqual(self.native.GetEyeParameter(C.byref(result)),-2)
        publish(EyeDataV2());self.assertEqual(self.native.Initial(2,None),0)
        self.assertEqual(self.native.GetEyeParameter(C.byref(result)),13)

        self.assertEqual(result.sensitive_factor,123.)
        self.assertEqual(self.native.SetEyeParameter(Parameter(2.)),1)
        server=self.start_server()
        try:
            self.assertEqual(self.native.GetEyeParameter(C.byref(result)),0)
            self.assertEqual(result.sensitive_factor,.007)
            self.assertEqual(self.native.SetEyeParameter(Parameter(.2)),0)
            self.assertEqual(self.runtime.get_gaze_sensitivity(),.2)
            self.assertTrue(self.smoother.enabled)
            self.runtime.consume(packet(0x508,pair(1)))
            gaze=Verbose();gaze.left.origin_mm.x=1
            self.runtime.consume(packet(0x505,HtcCallbackSample(1,10,bytes(gaze))))
            gaze.left.origin_mm.x=3
            output=self.runtime.consume(packet(0x505,HtcCallbackSample(2,11,bytes(gaze))))
            self.assertTrue(1<output.verbose.left.origin_mm.x<3)
            self.assertEqual(self.native.GetEyeParameter(C.byref(result)),0)
            self.assertEqual(result.sensitive_factor,.2)
            self.assertEqual(self.native.SetEyeParameter(Parameter(1.)),0)
            self.assertFalse(self.smoother.enabled)
            nan_bits=bytes.fromhex('070000000000f8ff')
            self.assertEqual(self.native.SetEyeParameter(Parameter.from_buffer_copy(nan_bits)),0)
            self.assertEqual(self.native.GetEyeParameter(C.byref(result)),0)
            self.assertEqual(bytes(result),nan_bits)
            self.assertFalse(self.smoother.enabled)
        finally:server.close()
        self.assertFalse((Path(self.tmp.name)/'eye-parameters.sock').exists())
        self.assertEqual(self.native.GetEyeParameter(C.byref(result)),13)

    def test_native_calibration_heuristic_uses_latest_service_measurement(self):
        result=C.c_uint8(0x7f)
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),-2)
        publish(EyeDataV2());self.assertEqual(self.native.Initial(2,None),0)
        server=self.start_server()
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),13)
        self.assertEqual(result.value,0x7f)
        gaze=Verbose();gaze.right.pupil_position.y=.5
        self.runtime.consume(packet(0x505,HtcCallbackSample(1,10,bytes(gaze))))
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),0)
        self.assertEqual(result.value,0)
        gaze.right.pupil_position.y=0
        self.runtime.consume(packet(0x505,HtcCallbackSample(2,11,bytes(gaze))))
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),0)
        self.assertEqual(result.value,1)
        server.close()
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),13)

    def test_native_calibration_status_with_partial_pupil_positions(self):
        publish(EyeDataV2());self.assertEqual(self.native.Initial(2,None),0)
        self.start_server();result=C.c_uint8(0x7f)
        gaze=Verbose();gaze.left.pupil_position.y=.5
        self.runtime.consume(packet(0x505,HtcCallbackSample(1,10,bytes(gaze),source_fields=frozenset((17,)))))
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),13)
        self.assertEqual(result.value,0x7f)
        self.runtime.consume(packet(0x505,HtcCallbackSample(2,11,bytes(gaze),source_fields=frozenset((16,)))))
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),0)
        self.assertEqual(result.value,0)

    def test_native_calibration_status_expires_and_recovers(self):
        now=[10.];self.runtime.max_measurement_age=.5;self.runtime.arrival_clock=lambda:now[0]
        publish(EyeDataV2());self.assertEqual(self.native.Initial(2,None),0)
        self.start_server();result=C.c_uint8(0x7f)
        gaze=Verbose();gaze.left.pupil_position.y=.5
        self.runtime.consume(packet(0x505,HtcCallbackSample(1,10,bytes(gaze))))
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),0)
        self.assertEqual(result.value,0)
        result.value=0x7f;now[0]=10.501
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),13)
        self.assertEqual(result.value,0x7f)
        self.runtime.consume(packet(0x505,HtcCallbackSample(2,11,bytes(gaze))))
        self.assertEqual(self.native.IsUserNeedCalibration(C.byref(result)),0)
        self.assertEqual(result.value,0)

    def test_bad_protocol_rejected_without_changing_sensitivity(self):
        server=self.start_server()
        try:
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.connect(str(server.path));client.sendall(struct.pack('<8sId',b'BADMAGIC',2,.5))
                data=client.recv(12)
            self.assertEqual(struct.unpack('<id',data)[0],1)
            self.assertEqual(self.runtime.get_gaze_sensitivity(),.007)
        finally:server.close()

    def test_existing_path_is_not_removed_or_replaced(self):
        path=Path(self.tmp.name)/'eye-parameters.sock';path.write_text('keep')
        with self.assertRaises(OSError):EyeParameterServer(self.runtime,directory=self.tmp.name).start()
        self.assertEqual(path.read_text(),'keep')

    def test_unavailable_runtime_is_not_served(self):
        runtime=EyeRuntime(Session(),association='latest-image',pipeline=CapturePipeline(),publisher=lambda _:None)
        try:
            with self.assertRaises(RuntimeError):EyeParameterServer(runtime,directory=self.tmp.name).start()
        finally:runtime.close()

    def test_service_owns_control_server_lifecycle(self):
        from sranipal_linux.eye_service import EyeService
        from test_eye_service import FakeSession
        service=EyeService(FakeSession(),clock_method='ctrl1',association='latest-image',sync_interval=5,
                           pipeline=CapturePipeline(),publisher=lambda _:None,
                           gaze_smoother=GazeSmoother(),gaze_clock=lambda:1.)
        try:
            try:service.enable_parameter_api(directory=self.tmp.name)
            except PermissionError as error:
                if error.errno==errno.EPERM:self.skipTest('Sandbox denies local Unix sockets')
                raise
            with self.assertRaises(RuntimeError):service.enable_parameter_api(directory=self.tmp.name)
            self.assertTrue((Path(self.tmp.name)/'eye-parameters.sock').exists())
        finally:service.close()
        self.assertFalse((Path(self.tmp.name)/'eye-parameters.sock').exists())
