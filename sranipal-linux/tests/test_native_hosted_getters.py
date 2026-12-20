"""Standard SDK getters use lifecycle-checked runtime output requests."""
import ctypes as C
import os
import struct
import tempfile
from types import SimpleNamespace
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from unittest.mock import patch

from sranipal_linux.frames import EyeData, EyeDataV2, LipDataV1, LipDataV2, LipWire, LipWireV1, Verbose, publish
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests


@unittest.skipUnless(os.getenv('SRANIPAL_TEST_LIBRARY'), 'Native library required')
class NativeHostedGetterTests(unittest.TestCase):
    def setUp(self):
        self.lib = C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        self.lib.SRanipalLinux_DestroyRuntimeConnection()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        environment = {key: value for key, value in os.environ.items() if not key.startswith('SRANIPAL_LINUX_')}
        environment.update(SRANIPAL_LINUX_FRAME_DIR=directory.name, SRANIPAL_LINUX_HID_NODE='frame',
                           SRANIPAL_LINUX_EYE_ENABLED='1')
        env = patch.dict(os.environ, environment, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')),
                                module_types=(9,10,11,12,14,15))
        self.requests, self.inject, self.command_inject = [], None, None
        original = ContextRequests.handle

        def handle(context, packet):
            header = RuntimeRequestHeader.decode(packet[:14])
            response = original(context, packet)
            if self.command_inject is not None:
                response = self.command_inject(header, response)
            if header.command == 17:
                module, = struct.unpack_from('<h', packet, 8)
                fields = [struct.unpack_from('<H', packet, 16+i*24)[0] for i in range(header.field1)]
                self.requests.append((module, fields))
                if self.inject is not None:
                    return self.inject(module, fields, response)
            return response

        handler = patch.object(ContextRequests, 'handle', handle)
        handler.start()
        self.addCleanup(handler.stop)
        port, _ = self.host.start(0, 0)
        os.environ['SRANIPAL_LINUX_MASTER_PORT'] = str(port)
        self.addCleanup(self.host.close)
        self.addCleanup(self.lib.SRanipalLinux_DestroyRuntimeConnection)

    def eye(self, sequence=37):
        frame = EyeDataV2()
        frame.frame_sequence, frame.timestamp = sequence, 99
        measured = Verbose()
        measured.left.validity = measured.right.validity = 15
        measured.left.openness, measured.right.openness = .25, .75
        measured.left.direction.x = .125
        self.legacy = tuple(C.c_float(x).value for x in (1,.2,.4,.6,.8,1.))
        self.modern = tuple(C.c_float(x).value for x in [1, *(.01*i for i in range(1,30))])
        self.eye_image = bytes([73])*20000
        publish(frame, eye_aux=bytes(measured)+struct.pack('<6f', *self.legacy)+
                self.eye_image+struct.pack('<30f', *self.modern))
        self.measurement = measured
        return frame

    def camera(self):
        return self.host._module_registry.modules[11]

    def prediction(self, selector):
        return self.host._module_registry.modules[(12,10,14,15)[selector]]

    def test_eye_getters_copy_camera_then_predictor_fields_and_project_original_values(self):
        frame = self.eye()
        for selector, cls, getter, values in ((0,EyeData,self.lib.GetEyeData,self.legacy),
                                            (2,EyeDataV2,self.lib.GetEyeData_v2,self.modern)):
            with self.subTest(selector=selector):
                self.assertEqual(self.lib.Initial(selector, None), 0)
                output = cls.from_buffer_copy(bytes([0xa5])*C.sizeof(cls))
                self.requests.clear()
                self.assertEqual(getter(C.byref(output)), 0)
                self.assertEqual(self.requests, [(self.camera(),[3]),(self.prediction(selector),[2,3,0])])
                self.assertEqual((output.frame_sequence,output.timestamp,output.no_user),(frame.frame_sequence,99,1))
                self.assertEqual((output.verbose.left.openness,output.verbose.right.openness),values[2:4])
                self.assertEqual(output.verbose.left.direction.x,.125)
                self.assertEqual(bytes(output)[1:4], bytes([0xa5])*3)
                if selector == 2:
                    self.assertEqual((output.left_expression.wide,output.right_expression.wide,
                                      output.left_expression.squeeze,output.right_expression.squeeze,
                                      output.left_expression.frown,output.right_expression.frown), values[4:10])

    def test_image_getter_preserves_camera_openness_and_returns_six_values(self):
        self.eye()
        self.assertEqual(self.lib.Initial(0,None),0)
        output = EyeData()
        image = (C.c_ubyte*20001)(*([0xa5]*20001))
        values = (C.c_float*7)(*([99.]*7))
        image_pointer, values_pointer = C.c_void_p(C.addressof(image)), C.c_void_p(C.addressof(values))
        self.assertEqual(self.lib.GetEyeDataAndImage(C.byref(output),C.byref(image_pointer),C.byref(values_pointer)),0)
        self.assertEqual(self.requests,[(self.camera(),[3]),(self.prediction(0),[2,3,0,1])])
        self.assertEqual((output.verbose.left.openness,output.verbose.right.openness),(.25,.75))
        self.assertEqual(list(values),[*self.legacy,99.])
        self.assertEqual(bytes(image),self.eye_image+b'\xa5')

    def test_shared_camera_stop_rejects_fresh_file_without_mutating_caller(self):
        self.eye()
        for selector in (0,2):
            self.assertEqual(self.lib.Initial(selector,None),0)
        self.assertEqual(self.lib.Release(0),0)
        self.eye(38)
        output = EyeDataV2.from_buffer_copy(bytes([0xa5])*240)
        self.requests.clear()
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(output)),-1)
        self.assertEqual(bytes(output),bytes([0xa5])*240)
        self.assertEqual(self.requests,[(self.camera(),[3])])
        self.assertEqual(self.lib.Initial(0,None),0)
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(output)),0)
        self.assertEqual(output.frame_sequence,38)

    def test_camera_error_is_untouched_but_predictor_error_keeps_camera_partial_write(self):
        self.eye()
        self.assertEqual(self.lib.Initial(2,None),0)
        for fail_camera in (True,False):
            with self.subTest(camera=fail_camera):
                def reject(module, fields, response):
                    if (fields == [3]) == fail_camera:
                        return response[:2]+struct.pack('<i',1011)+response[6:]
                    return response
                self.inject = reject
                output = EyeDataV2.from_buffer_copy(bytes([0xa5])*240)
                self.assertEqual(self.lib.GetEyeData_v2(C.byref(output)),1011)
                expected = bytearray([0xa5]*240)
                if not fail_camera:
                    expected[16:216] = bytes(self.measurement)
                self.assertEqual(bytes(output),bytes(expected))

    def test_failed_predictor_reinitialization_does_not_become_camera_only(self):
        self.eye()
        self.assertEqual(self.lib.Initial(0,None),0)
        self.command_inject = lambda header,reply: (
            reply[:2]+struct.pack('<i',1023)+reply[6:] if header.command == 16 else reply)
        self.assertEqual(self.lib.Initial(0,None),1023)
        self.command_inject = None
        # Failed Initial preserves the old initialized flag, but clears that
        # predictor global. Another SDK version can recreate the shared camera.
        self.assertEqual(self.lib.Initial(2,None),0)
        self.requests.clear()
        output = EyeData.from_buffer_copy(bytes([0xa5])*C.sizeof(EyeData))
        self.assertEqual(self.lib.GetEyeData(C.byref(output)),1011)
        expected = bytearray([0xa5]*C.sizeof(EyeData))
        expected[16:216] = bytes(self.measurement)
        self.assertEqual(bytes(output),bytes(expected))
        self.assertEqual(self.requests,[(self.camera(),[3]),(-1,[2,3,0])])

    def test_stop_between_camera_and_predictor_rejects_second_half(self):
        self.eye()
        self.assertEqual(self.lib.Initial(2,None),0)
        def stop_after_camera(module, fields, response):
            if fields == [3]:
                with self.host._lock:
                    self.host._module_registry.command(13,module,os.getpid())
            return response
        self.inject = stop_after_camera
        output = EyeDataV2.from_buffer_copy(bytes([0xa5])*240)
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(output)),13)
        expected = bytearray([0xa5]*240)
        expected[16:216] = bytes(self.measurement)
        self.assertEqual(bytes(output),bytes(expected))

    def test_malformed_predictor_lengths_cannot_overwrite_metadata_or_target_buffer(self):
        self.eye()
        self.assertEqual(self.lib.Initial(2,None),0)
        def corrupt(module, fields, response):
            if fields == [2,3,0]:
                reply = bytearray(response)
                struct.pack_into('<Q',reply,6+8,8)
                return bytes(reply)
            return response
        self.inject = corrupt
        output = EyeDataV2.from_buffer_copy(bytes([0xa5])*240)
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(output)),13)
        expected = bytearray([0xa5]*240)
        expected[16:216] = bytes(self.measurement)
        self.assertEqual(bytes(output),bytes(expected))
        self.assertEqual(self.lib.GetEyeData_v2(C.byref(output)),-2)

    def test_lip_fields_optional_image_and_error_outputs_match_original_contract(self):
        for selector, wire_type, cls, getter in ((1,LipWireV1,LipDataV1,self.lib.GetLipData),
                                               (3,LipWire,LipDataV2,self.lib.GetLipData_v2)):
            with self.subTest(selector=selector):
                frame = wire_type()
                frame.frame,frame.time = 7,19
                frame.weights[4] = .75
                preview = bytes([83])*320000
                publish(frame,preview=preview)
                self.assertEqual(self.lib.Initial(selector,None),0)
                for with_image in (False,True):
                    output = cls.from_buffer_copy(bytes([0xa5])*C.sizeof(cls))
                    image = (C.c_ubyte*320001)(*([0xa5]*320001))
                    output.image = C.addressof(image) if with_image else None
                    self.requests.clear()
                    self.assertEqual(getter(C.byref(output)),0)
                    self.assertEqual(self.requests,[(self.prediction(selector),[2,3,0,1] if with_image else [2,3,0])])
                    self.assertEqual((output.frame,output.time,output.weights[4]),(7,19,.75))
                    self.assertEqual(bytes(image),preview+b'\xa5' if with_image else bytes([0xa5])*320001)
                    before, old_image = bytes(output),bytes(image)
                    self.inject = lambda module,fields,response: response[:2]+struct.pack('<i',13)+response[6:]
                    self.assertEqual(getter(C.byref(output)),13)
                    self.assertEqual((bytes(output),bytes(image)),(before,old_image))
                    self.inject = None


if __name__ == '__main__':
    unittest.main()
