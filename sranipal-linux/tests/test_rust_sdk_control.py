"""Compare native ViveSR control requests with Python dispatch and original wire layouts."""
from contextlib import ExitStack
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call

from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleInfo
from sranipal_linux.runtime_server import ContextRequests
from sranipal_linux.rust_library import default_library
from test_runtime_global_modules import WireClient
from test_rust_hosted_eye_prediction import private_runtime


def packet(command, parameter=0, kind=0, payload=b''):
    return struct.pack('<IHHhhH', 0xfeedface, 0xffff, command, -32768, parameter, kind) + payload


def reply(status, extra=b''):
    return struct.pack('<Hi', 0xffff, status) + extra


@unittest.skipUnless(default_library().is_file(), 'Build the Rust SDK control library first')
class RustSdkControlTests(unittest.TestCase):
    def setUp(self):
        from sranipal_linux.rust_sdk_control import RustSdkControl
        self.native = RustSdkControl()

    def servers(self):
        for codec in (None, self.native):
            backend = Mock()
            yield backend, ContextRequests(backend, control_codec=codec)

    def test_context_notifications_follow_backend_outcome_and_ignore_version_bytes(self):
        for command, method, hook in ((1, 'create_context', 'on_create'), (2, 'destroy_context', 'on_destroy')):
            for status in (0, -2147483648, 2147483647):
                for body in (b'', b'v1\x00\xff' * 100):
                    for backend, server in self.servers():
                        events = Mock()
                        events.attach_mock(backend, 'backend')
                        server.on_create, server.on_destroy = events.on_create, events.on_destroy
                        getattr(backend, method).return_value = status
                        self.assertEqual(server.handle(packet(command, -7, 0xbeef, body)), reply(status))
                        operation = call.backend.create_context('', 0) if command == 1 else call.backend.destroy_context()
                        self.assertEqual(events.mock_calls, [operation, getattr(call, hook)(status)])

    def test_information_keeps_every_record_byte_including_error_replies(self):
        record = bytes((i*17) & 0xff for i in range(20))
        for status in (0, 1011, -2):
            for backend, server in self.servers():
                backend.get_module_info.return_value = status, ModuleInfo(record)
                self.assertEqual(server.handle(packet(21, -1, 0xff, b'\xa5'*20)), reply(status, record))
                self.assertEqual(backend.method_calls, [call.get_module_info(-32768)])

    def test_boolean_and_clock_controls_preserve_bytes_and_unsigned_clock_halves(self):
        for backend, server in self.servers():
            backend.set_bool.return_value = -7
            for raw in (0, 1, 0xff):
                self.assertEqual(server.handle(packet(20, -1, 0, bytes([raw]))), reply(-7))
                backend.set_bool.assert_called_with(-32768, -1, raw)
            for truth in (0, 1, 42):
                backend.get_bool.return_value = 1011, truth
                self.assertEqual(server.handle(packet(19, 32767, 0, b'\xff')), reply(1011, bytes([bool(truth)])))
                backend.get_bool.assert_called_with(-32768, 32767)
            backend.get_clock_words.return_value = -7, 0xffffffff, 0x80000001
            self.assertEqual(server.handle(packet(19, -15, 4, b'\xff'*8)),
                             reply(-7, struct.pack('<II', 0xffffffff, 0x80000001)))
            backend.get_clock_words.assert_called_once_with(-32768, -15)

    def test_double_parameters_preserve_signed_zero_infinities_and_nan_payload(self):
        for bits in (0x8000000000000000, 0x7ff0000000000000, 0xfff0000000000000, 0x7ff8000000000421):
            data = struct.pack('<Q', bits)
            value, = struct.unpack('<d', data)
            for backend, server in self.servers():
                backend.gaze_parameter.return_value = -1, value
                self.assertEqual(server.handle(packet(19, -1, 3, b'\xab'*8)), reply(-1, data))
                backend.gaze_parameter.assert_called_once_with(-32768, -1, None)
                self.assertEqual(server.handle(packet(20, -1, 3, data)), reply(-1))
                module, parameter, observed = backend.gaze_parameter.call_args.args
                self.assertEqual((module, parameter, struct.pack('<d', observed)), (-32768, -1, data))

    def test_calibration_handles_vector_layout_and_unsupported_parameters(self):
        handle = struct.pack('<i', -0x80000000)
        vector = struct.pack('<III', 0x80000000, 0x7fc00021, 0x7f800000)
        for backend, server in self.servers():
            backend.calibration.return_value = -2, -0x80000000
            self.assertEqual(server.handle(packet(19, 4, 4, b'\xff'*8)), reply(-2, handle + bytes(4)))
            backend.calibration.assert_called_once_with(-32768, 4, 0, ())
            for param in range(5, 13):
                with self.subTest(parameter=param):
                    payload = handle + vector if param in (7, 10) else handle
                    self.assertEqual(server.handle(packet(20, param, 4, payload)), reply(-2))
                    module, received, value, coords = backend.calibration.call_args.args
                    self.assertEqual((module, received, value), (-32768, param, -0x80000000))
                    if param in (7, 10):
                        self.assertEqual(struct.pack('<3f', *coords), vector)
                    else:
                        self.assertEqual(coords, ())
            backend.reset_mock()
            for param in (-32768, 4, 13, 32767):
                self.assertEqual(server.handle(packet(20, param, 4, handle)), reply(1))
            self.assertEqual(backend.method_calls, [])

    def test_malformed_fixed_requests_never_dispatch(self):
        valid = (packet(19, 14, 0, b'\x00'), packet(20, 14, 0, b'\x00'),
                 packet(19, 1, 3, bytes(8)), packet(20, 1, 3, bytes(8)),
                 packet(19, 4, 4, bytes(8)), packet(20, 5, 4, bytes(4)),
                 packet(20, 7, 4, bytes(16)), packet(20, -1, 4, bytes(4)),
                 packet(21, 0, 0, bytes(20)))
        cases = [b for message in valid for b in (message[:-1], message+b'\0')]
        cases += [packet(19, 0, 2, bytes(8)), packet(20, 0, 0xffff, b'\0')]
        for backend, server in self.servers():
            for data in cases:
                with self.subTest(command=data[6], kind=data[12], size=len(data)):
                    with self.assertRaises(ValueError):
                        server.handle(data)
            self.assertEqual(backend.method_calls, [])

    def test_native_control_host_round_trip_preserves_record_on_context_loss(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as owned:
            owned.enter_context(private_runtime(Path(tmp)))
            host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')),
                               module_types=(11, 14), control_backend='rust')
            codec = Mock(wraps=host._control_codec)
            host._control_codec = codec
            port, _ = host.start(0, 0)
            owned.callback(host.close)
            self.assertEqual(host.control_backend, 'rust')
            client = WireClient(port, 0x80000000)
            owned.callback(client.close)
            self.assertEqual(client.info(0xffff), (-2, bytes(20)))
            self.assertEqual(client.register(), 0)
            status, camera = client.create(11)
            self.assertEqual(status, 0)
            self.assertEqual(client.request(19, camera, 14, 0, payload=b'\xff'), (0, b'\x01'))
            self.assertEqual(client.request(19, camera, 4, 4, payload=bytes(8)), (1025, bytes(8)))
            self.assertEqual(client.request(2, payload=b'ignored'), (0, b''))
            self.assertEqual(client.info(camera), (-2, bytes(20)))
            self.assertEqual(client.request(19, camera, 14, 0, payload=b'\xff'), (-2, b'\x00'))
            commands = [struct.unpack_from('<H', args.args[0], 6)[0] for args in codec.handle.call_args_list]
            self.assertEqual(commands, [21, 1, 10, 19, 19, 2, 21, 19])


if __name__ == '__main__':
    unittest.main()
