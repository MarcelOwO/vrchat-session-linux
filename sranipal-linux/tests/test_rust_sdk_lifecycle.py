"""Exercise ViveSR master commands 10–16 through the native codec and real host."""
from contextlib import ExitStack
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call

from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleCommand
from sranipal_linux.runtime_server import ContextRequests
from sranipal_linux.rust_library import default_library
from test_runtime_global_modules import WireClient
from test_rust_hosted_eye_prediction import private_runtime


@unittest.skipUnless(default_library().is_file(), 'Build the Rust lifecycle codec first')
class RustSdkLifecycleTests(unittest.TestCase):
    def test_every_command_preserves_signed_fields_process_id_and_reply_width(self):
        from sranipal_linux.rust_sdk_control import RustSdkControl
        codec = RustSdkControl()
        dispatch = Mock(wraps=codec.lifecycle.handle)
        codec.lifecycle.handle = dispatch
        # Reserved words on create/lifecycle are populated as they can be in a client.
        fields = (-0x8000, 0x7fff, -1)
        for sequence, pid, status, handle in (
                (0, 0, 0, 0x7fffffff),
                (0xffff, 0xffffffff, -2, -0x80000000),
                (0x8001, 0xfedcba98, -0x80000000, -1),
                (1, 0x80000000, 0x7fffffff, 0)):
            for command in range(10, 17):
                packet = struct.pack('<IHHhhh', pid, sequence, command, *fields)
                expected = struct.pack('<Hi', sequence, status)
                if command == 10:
                    expected += struct.pack('<i', handle)
                    operation = call.create_module(fields[0])
                elif command == 16:
                    operation = call.link_modules(*fields)
                elif command in (12, 13):
                    operation = call.module_command(ModuleCommand(command), fields[0], process_id=pid)
                else:
                    operation = call.module_command(ModuleCommand(command), fields[0])
                for selected in (None, codec):
                    with self.subTest(sequence=sequence, command=command, native=selected is not None):
                        backend = Mock()
                        backend.create_module.return_value = status, handle
                        backend.module_command.return_value = backend.link_modules.return_value = status
                        server = ContextRequests(backend, control_codec=selected)
                        self.assertEqual(server.handle(packet), expected)
                        self.assertEqual(backend.method_calls, [operation])
                        if selected is not None:
                            dispatch.assert_called_once_with(packet, backend)
                            dispatch.reset_mock()

    def test_incomplete_and_oversized_packets_cannot_mutate_modules(self):
        from sranipal_linux.rust_sdk_control import RustSdkControl
        codec = RustSdkControl()
        for command in range(10, 17):
            packet = struct.pack('<IHHhhh', 91, 0x8000, command, 1, -1, 0)
            for bad in (packet[:13], packet + b'\x00', packet + bytes(24), bytearray(packet)):
                for selected in (None, codec):
                    with self.subTest(command=command, length=len(bad), native=selected is not None):
                        backend = Mock()
                        with self.assertRaises(ValueError):
                            ContextRequests(backend, control_codec=selected).handle(bad)
                        self.assertEqual(backend.method_calls, [])

    def test_loopback_clients_share_links_and_release_only_their_start_ownership(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as owned:
            owned.enter_context(private_runtime(Path(tmp)))
            service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
            host = RuntimeHost(service, module_types=(11, 14), registry_backend='rust',
                               control_backend='rust')
            port, _ = host.start(0, 0)
            owned.callback(host.close)
            self.assertEqual(host.control_backend, 'rust')
            first, alias, second = (WireClient(port, pid) for pid in
                                    (0xffffffff, 0xffffffff, 0x80000001))
            for client in (first, alias, second):
                owned.callback(client.close)
            # The master returns a full create result even when it rejects the call.
            self.assertEqual(first.create(11), (-2, -0x80000000))
            self.assertEqual(alias.request(16, 0, 1, 0xffff), (-2, b''))
            for client in (first, alias, second):
                self.assertEqual(client.register(), 0)
            self.assertEqual(first.create(0xffff), (1, -0x80000000))
            camera, predictor = (first.create(kind) for kind in (11, 14))
            self.assertEqual((camera[0], predictor[0]), (0, 0))
            camera, predictor = camera[1], predictor[1]
            self.assertNotEqual(camera, predictor)
            self.assertEqual(second.create(11), (0, camera))
            self.assertEqual(second.request(16, camera, 0xffff, 2), (1011, b''))
            self.assertEqual(second.request(16, camera, predictor, 2), (1013, b''))
            self.assertEqual(second.request(16, camera, predictor), (1014, b''))

            for handle in (camera, predictor):
                self.assertEqual(first.request(12, handle), (1021, b''))
                self.assertEqual(first.request(11, handle), (0, b''))
                for client in (first, alias, second):
                    self.assertEqual(client.request(12, handle), (0, b''))
                self.assertEqual(host._module_registry.owners[handle], {first.pid, second.pid})
            for mode, active in ((1, {14}), (0, {14}), (0xffff, set()), (0, {14})):
                self.assertEqual(second.request(16, camera, predictor, mode), (0, b''))
                self.assertEqual(host.tracking_status_modules()[0], active)

            for handle in (camera, predictor):
                self.assertEqual(alias.request(13, handle), (0, b''))
                self.assertEqual(host._module_registry.owners[handle], {second.pid})
            self.assertEqual(host.tracking_status_modules()[0], {14})
            for handle in (predictor, camera):
                self.assertEqual(second.request(13, handle), (0, b''))
                self.assertEqual(host._module_registry.owners[handle], set())
                self.assertEqual(second.request(14, handle), (0, b''))
                self.assertEqual(second.request(15, handle), (0, b''))
                self.assertEqual(first.request(11, handle), (1011, b''))
            self.assertEqual(host._module_registry.links, set())
            self.assertEqual(host.tracking_status_modules()[0], set())


if __name__ == '__main__':
    unittest.main()
