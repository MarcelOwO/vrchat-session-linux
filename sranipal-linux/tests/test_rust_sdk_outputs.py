"""Compare both ViveSR master-port output codecs and poll a real host from the SDK."""
from contextlib import ExitStack
import ctypes as C
import hashlib
import os
from pathlib import Path
import struct
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from sranipal_linux.frames import LipDataV1, LipDataV2
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests
from sranipal_linux.rust_library import default_library
from test_hosted_facial import raw_sample
from test_runtime_global_modules import WireClient
from test_rust_host_registry_clients import open_sdk
from test_rust_hosted_eye_prediction import SDK, private_runtime


def request(command, fields, *, sequence=0x8037, module=0xfffe, count=None):
    declared = len(fields) if count is None else count
    header = RuntimeRequestHeader(0xfedcba98, sequence, command, module, declared, 0xabcd)
    # Reserved words and sender-side pointers in the descriptors must never be echoed.
    records = bytearray((i * 19 + 37) & 0xff for i in range(24 * len(fields)))
    for i, field in enumerate(fields):
        struct.pack_into('<H', records, 24*i + 2, field)
    return header.encode() + records


def descriptors(fields, sizes):
    return b''.join(struct.pack('<2xH4xQ8x', field, size) for field, size in zip(fields, sizes))


@unittest.skipUnless(default_library().is_file(), 'Build the Rust SDK polling library first')
class RustSdkOutputTests(unittest.TestCase):
    def setUp(self):
        from sranipal_linux.rust_sdk_outputs import RustSdkOutputs
        self.codec = RustSdkOutputs()

    def compare(self, command, fields, result, expected, *, sequence=0x8037, module=0xfffe):
        packet = request(command, fields, sequence=sequence, module=module)
        for native in (False, True):
            with self.subTest(command=command, native=native, sequence=sequence):
                backend = Mock()
                backend.output_fields.return_value = result
                server = ContextRequests(backend, output_codec=self.codec) if native else ContextRequests(backend)
                self.assertEqual(server.handle(packet), expected)
                options = {'sizes_only': True} if command == 18 else {'sequence': sequence}
                backend.output_fields.assert_called_once_with(module, list(fields), **options)

    def test_data_preserves_shuffled_duplicates_and_empty_fields_at_64_descriptor_limit(self):
        fields = (0xffff, 2, 0, 0x8000, 2, 0, 0xffff, 1) * 8
        values = {0xffff:b'last\0field', 2:b'\0\x01\0', 0:b'', 0x8000:b'\x00', 1:b'x'}
        data = tuple(values[i] for i in fields)
        reply = struct.pack('<Hi', 0x8037, 0) + descriptors(fields, list(map(len, data))) + b''.join(data)
        self.compare(17, fields, (0, data), reply)
        self.compare(17, (7,), (0, (b'',)), struct.pack('<Hi', 0x8037, 0) + descriptors([7], [0]))

    def test_size_only_preserves_uint64_lengths_without_allocating_a_payload(self):
        fields = (2, 0, 1, 3, 0)
        sizes = (0xffffffff, 1 << 32, 0, (1 << 64)-1, 1 << 32)
        reply = struct.pack('<Hi', 0xffff, 0) + descriptors(fields, sizes)
        self.compare(18, fields, (0, sizes), reply, sequence=0xffff, module=0x8000)

    def test_status_only_errors_do_not_publish_descriptors_or_partial_outputs(self):
        fields = (2, 1, 2)
        for status in (-0x80000000, -2, 13, 1011, 0x7fffffff):
            expected = struct.pack('<Hi', 0, status)
            self.compare(17, fields, (status, (b'ignored\x00',)), expected, sequence=0, module=0)
            self.compare(18, fields, (status, (0xffffffff,)), expected, sequence=0, module=0)

    def test_invalid_counts_and_packet_sizes_never_call_output_backend(self):
        for command in (17, 18):
            good = request(command, [0])
            malformed = (good[:13], good[:-1], good+b'\x00', request(command, [], count=0),
                         request(command, [7], count=2), request(command, [], count=65535),
                         request(command, [5]*65))
            for native in (False, True):
                backend = Mock()
                server = ContextRequests(backend, output_codec=self.codec) if native else ContextRequests(backend)
                for packet in malformed:
                    with self.subTest(native=native, command=command, length=len(packet)):
                        with self.assertRaises(ValueError):
                            server.handle(packet)
                backend.output_fields.assert_not_called()

    @unittest.skipUnless(SDK.is_file(), 'Requires the compiled Linux SDK')
    def test_compiled_sdk_polls_both_facial_predictors_on_the_native_master_port(self):
        with tempfile.TemporaryDirectory() as name, ExitStack() as owned:
            owned.enter_context(private_runtime(Path(name)))
            runtime = SimpleNamespace()
            runtime.attach_hosted_facial = lambda engine: setattr(runtime, 'facial', engine)
            host = RuntimeHost(SimpleNamespace(runtime=runtime, state=SimpleNamespace(value='streaming')),
                               module_types=(9, 10, 15), output_backend='rust')
            port, _ = host.start(0, 0)
            owned.callback(host.close)
            os.environ['SRANIPAL_LINUX_MASTER_PORT'] = str(port)
            sdk = open_sdk()
            sdk.SRanipalLinux_DestroyRuntimeConnection()
            owned.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)
            for selector in (1, 3):
                self.assertEqual(sdk.Initial(selector, None), 0)
                owned.callback(sdk.Release, selector)

            preview = bytes(range(256)) * 1250
            for i in range(1, 41):
                runtime.facial.feed(preview, raw_sample(i), timestamp_ms=i*16, published_ns=time.monotonic_ns())

            wire = WireClient(port, os.getpid())
            owned.callback(wire.close)
            self.assertEqual(wire.register(), 0)
            for kind, frame_type, getter in ((10, LipDataV1, sdk.GetLipData), (15, LipDataV2, sdk.GetLipData_v2)):
                with self.subTest(module_kind=kind):
                    snapshot = runtime.facial.read(kind)
                    weights, image, frame_id, stamp = snapshot.fields
                    self.assertEqual(image, preview)
                    self.assertTrue(any(weights))
                    result = frame_type()
                    image_buffer = C.create_string_buffer(len(image) + 1)
                    image_buffer[-1] = b'!'
                    result.image = C.addressof(image_buffer)
                    self.assertEqual(getter(C.byref(result)), 0)
                    self.assertEqual(bytes(result.weights), weights)
                    self.assertEqual(struct.pack('<ii', result.frame, result.time), frame_id+stamp)
                    self.assertEqual(image_buffer.raw, preview+b'!')

                    status, handle = wire.create(kind)
                    self.assertEqual(status, 0)
                    fields = (1, 0, 1, 2, 3)
                    packet = request(18, fields, sequence=0xffff, module=handle)
                    status, answer = wire.request(18, handle, len(fields), payload=packet[14:], sequence=0xffff)
                    self.assertEqual(status, 0)
                    self.assertEqual(answer, descriptors(fields, (320000, len(weights), 320000, 4, 4)))

            # The maximum legal repeated facial-image request spans many TCP reads.
            fields = (1,) * 64
            packet = request(17, fields, sequence=0, module=handle)
            status, answer = wire.request(17, handle, len(fields), payload=packet[14:], sequence=0)
            self.assertEqual(status, 0)
            descriptor_bytes = descriptors(fields, [len(preview)] * len(fields))
            self.assertEqual(answer[:len(descriptor_bytes)], descriptor_bytes)
            payload = memoryview(answer)[len(descriptor_bytes):]
            self.assertEqual(len(payload), 20_480_000)
            expected = hashlib.sha256()
            for _ in fields:
                expected.update(preview)
            self.assertEqual(hashlib.sha256(payload).digest(), expected.digest())


if __name__ == '__main__':
    unittest.main()
