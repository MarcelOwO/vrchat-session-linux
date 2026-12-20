"""An SDK eye read spans two requests while another client joins or leaves."""
from contextlib import ExitStack
import ctypes as C
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.frames import EYE_PREDICTION_END, EyeDataV2, publish
from sranipal_linux.runtime_connection import RegistrationBackend
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleCommand, RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests
from sranipal_linux.runtime_tcp import RuntimeRequestChannel
from sranipal_linux.rust_library import default_library
from test_rust_hosted_eye_prediction import SDK, private_runtime


@unittest.skipUnless(SDK.is_file(), 'Requires the compiled Linux SDK')
class HostRegistryInterleavingTests(unittest.TestCase):
    def exercise_read(self, backend):
        with tempfile.TemporaryDirectory() as name, ExitStack() as cleanup:
            cleanup.enter_context(private_runtime(Path(name)))
            host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')),
                               registry_backend=backend)
            port, _ = host.start(0, 0)
            cleanup.callback(host.close)
            os.environ['SRANIPAL_LINUX_MASTER_PORT'] = str(port)
            sdk = C.CDLL(str(SDK))
            sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
            sdk.SRanipalLinux_DestroyRuntimeConnection()
            cleanup.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)
            original = ContextRequests.handle
            command = None

            def after_camera(context, packet):
                response = original(context, packet)
                header = RuntimeRequestHeader.decode(packet[:14])
                if (command is not None and header.command == 17 and header.process_id == os.getpid()
                        and header.field1 == 1 and struct.unpack_from('<H', packet, 16)[0] == 3):
                    # The camera has captured a snapshot; the SDK cannot issue
                    # its predictor read until this response reaches the socket.
                    for handle in (camera, predictor):
                        statuses.append(peer.module_command(command, handle))
                return response

            cleanup.enter_context(patch.object(ContextRequests, 'handle', after_camera))
            self.assertEqual(sdk.Initial(2, None), 0)
            channel = RuntimeRequestChannel(port, timeout=1.)
            cleanup.callback(channel.close)
            peer_pid = os.getpid() + 1
            peer = RegistrationBackend(channel, peer_pid, 'test')
            self.assertEqual(peer.create_context('', 0), 0)
            registry = host._module_registry
            camera, predictor = (registry.modules[kind] for kind in (11, 14))
            frame = EyeDataV2()
            frame.frame_sequence = 37
            for command in (ModuleCommand.START, ModuleCommand.STOP):
                with self.subTest(command=command):
                    statuses = []
                    publish(frame, eye_aux=bytes(EYE_PREDICTION_END))
                    revision, read_revision = registry.revision, registry.read_revision
                    output = EyeDataV2()
                    result = sdk.GetEyeData_v2(C.byref(output))
                    self.assertEqual(statuses, [0, 0])
                    self.assertEqual(result, 0)
                    self.assertEqual(output.frame_sequence, frame.frame_sequence)
                    self.assertEqual(registry.revision, revision + 2)
                    self.assertEqual(registry.read_revision, read_revision)
                    owners = {os.getpid(), peer_pid} if command == ModuleCommand.START else {os.getpid()}
                    for handle in (camera, predictor):
                        self.assertEqual(registry.states[handle], 2)
                        self.assertEqual(registry.owners[handle], owners)

    def test_python_shared_modules(self):
        self.exercise_read('python')

    @unittest.skipUnless(default_library().is_file(), 'Requires the Rust runtime library')
    def test_rust_shared_modules(self):
        self.exercise_read('rust')


if __name__ == '__main__':
    unittest.main()
