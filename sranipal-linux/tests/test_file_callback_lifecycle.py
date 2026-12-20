"""Read wearable eye publications through the native SDK callback listener."""
from contextlib import ExitStack
import os
import socket
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.frames import EyeDataV2
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleCommand
from sranipal_linux.rust_library import default_library
from test_runtime_global_modules import WireClient


@unittest.skipUnless(default_library().is_file(), 'Build the Rust callback library first')
class FileCallbackLifecycleTests(unittest.TestCase):
    def test_wearable_camera_survives_capture_replacement_and_retires_on_module_destroy(self):
        with ExitStack() as resources:
            directory = resources.enter_context(tempfile.TemporaryDirectory())
            resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory))
            reference = resources.enter_context(patch(
                'sranipal_linux.runtime_host._serve_subscriber',
                side_effect=AssertionError('Unexpected Python callback delivery'),
            ))
            service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
            host = RuntimeHost(service, module_types=(11,), registry_backend='rust',
                               transport_backend='rust', callback_backend='rust')
            master, _ = host.start(0, 0)
            resources.callback(host.close)
            client = WireClient(master, 480)
            resources.callback(client.close)
            self.assertEqual(client.register(), 0)

            def start_camera():
                status, handle = client.create(11)
                self.assertEqual(status, 0)
                for command in (ModuleCommand.INITIALIZE, ModuleCommand.START):
                    self.assertEqual(client.command(command, handle), 0)
                status, info = client.info(handle)
                self.assertEqual(status, 0)
                return handle, struct.unpack_from('<H', info, 12)[0]

            def subscribe(port):
                peer = resources.enter_context(socket.create_connection(('127.0.0.1', port), timeout=2))
                reader = resources.enter_context(peer.makefile('rb'))
                peer.sendall(bytes.fromhex('0053500000210000'))
                self.assertEqual(reader.read(8), bytes.fromhex('0053500000200000'))
                return reader

            def new_writer():
                return resources.enter_context(FrameLease(('eye',), wearable_only=True))

            def check_frame(writer, reader, sequence, openness):
                frame = EyeDataV2()
                frame.frame_sequence, frame.timestamp = sequence, sequence * 8
                frame.verbose.left.validity = 8
                frame.verbose.left.openness = openness
                writer(frame)
                expected = bytes(20000) + struct.pack('<ii', sequence, sequence * 8) + bytes(frame.verbose)
                self.assertEqual(reader.read(8), struct.pack('>Q', len(expected)))
                self.assertEqual(reader.read(len(expected)), expected)

            camera, port = start_camera()
            first = subscribe(port)
            writer = new_writer()
            check_frame(writer, first, 21, .25)

            service.state.value = 'closed'
            writer.close()
            host.replace_service(SimpleNamespace(state=SimpleNamespace(value='streaming')))
            recovered = new_writer()
            # A new capture can repeat a sequence on an existing registration.
            check_frame(recovered, first, 21, .75)

            self.assertEqual(client.command(ModuleCommand.DESTROY, camera), 0)
            recovered.close()
            _, same_port = start_camera()
            self.assertEqual(same_port, port)
            self.assertEqual(first.read(1), b'')
            replacement = subscribe(same_port)
            check_frame(new_writer(), replacement, 1, .5)
            reference.assert_not_called()
