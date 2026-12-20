"""Exercise the default Python SDK host in a fresh interpreter without a Rust library."""
from contextlib import ExitStack
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest


PROJECT = Path(__file__).resolve().parents[1]


def python_host_probe():
    # Install before importing the tracking package. Also record failed attempts
    # in case a future default silently catches the loader error and falls back.
    attempts = []

    def audit(event, args):
        if event == 'ctypes.dlopen' and args[0] is not None:
            name = os.fsdecode(args[0])
            if 'libsranipal_ffi' in name:
                attempts.append(name)

    sys.addaudithook(audit)
    from sranipal_linux.runtime_host import RuntimeHost
    from sranipal_linux.runtime_protocol import ModuleCommand
    from sranipal_linux.runtime_tcp import RuntimeRequestChannel
    from test_runtime_global_modules import WireClient
    from verify_windows_callback_burst import FileInputs

    checks = unittest.TestCase()
    checks.assertFalse(Path(os.environ['SRANIPAL_LINUX_RUST_LIBRARY']).exists())
    directory = Path(os.environ['SRANIPAL_LINUX_FRAME_DIR'])
    inputs = FileInputs()
    legacy, modern = inputs.lips
    face_meta = struct.pack('<ii', modern.frame, modern.time)
    eye_meta = struct.pack('<ii', inputs.eye.frame_sequence, inputs.eye.timestamp)
    eye_image = inputs.eye_aux[224:20224]
    expected = {
        9: inputs.face_image + face_meta,
        10: bytes(legacy.weights) + inputs.face_image + face_meta,
        15: bytes(modern.weights) + inputs.face_image + face_meta,
        11: eye_image + eye_meta + bytes(inputs.eye.verbose),
        12: inputs.eye_aux[200:224] + eye_image + eye_meta,
        14: inputs.eye_aux[20224:] + eye_image + eye_meta,
    }
    service = SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=inputs)
    host = RuntimeHost(service, module_types=tuple(expected), announce=True)
    checks.assertEqual((host.transport_backend, host.control_backend, host.registry_backend,
                        host.output_backend, host.callback_backend), ('python',) * 5)

    with ExitStack() as resources:
        ports = host.start(0, 0)
        resources.callback(host.close)
        announcement = (directory / 'eye.ports').read_bytes()
        magic, master, alive = struct.unpack('<8sHH', announcement)
        checks.assertEqual((magic, (master, alive)), (b'SRPORT01', ports))
        liveness = RuntimeRequestChannel(alive, 3)
        resources.callback(liveness.close)
        liveness.send_request(b'Are you alive?')
        checks.assertEqual(liveness.receive_callback(time.monotonic() + 3), b'\0')
        client = WireClient(master, os.getpid())
        resources.callback(client.close)
        checks.assertEqual(client.register(), 0)
        handles = {}
        for kind in expected:
            status, handles[kind] = client.create(kind)
            checks.assertEqual(status, 0)
            checks.assertEqual(client.command(ModuleCommand.INITIALIZE, handles[kind]), 0)
            checks.assertEqual(client.command(ModuleCommand.START, handles[kind]), 0)

        callback_ports = set()
        for kind, body in expected.items():
            status, info = client.info(handles[kind])
            checks.assertEqual(status, 0)
            checks.assertEqual(info[4], 2)
            port, = struct.unpack_from('<H', info, 12)
            callback_ports.add(port)
            with socket.create_connection(('127.0.0.1', port), timeout=3) as peer, peer.makefile('rb') as reader:
                peer.sendall(bytes.fromhex('0053500000210000'))
                checks.assertEqual(reader.read(8), bytes.fromhex('0053500000200000'))
                inputs.publish()
                length, = struct.unpack('>Q', reader.read(8))
                checks.assertEqual(length, len(body))
                checks.assertTrue(reader.read(length) == body, f'Module {kind} returned a different callback body')
            # Read every field directly too, independently of the callback connection.
            inputs.publish()
            fields = list(range(3 if kind == 9 else 4))
            status, polled = client.output(handles[kind], fields)
            checks.assertEqual(status, 0)
            checks.assertTrue(polled == body, f'Module {kind} returned a different polling body')
        checks.assertEqual(len(callback_ports), 6)

    checks.assertEqual(attempts, [], 'The default Python host attempted to load the project Rust library')
    checks.assertNotIn('libsranipal_ffi', Path('/proc/self/maps').read_text())


class PythonTrackingIndependenceTests(unittest.TestCase):
    def test_default_host_serves_all_eye_and_lip_callbacks_without_the_rust_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {name: value for name, value in os.environ.items() if not name.startswith('SRANIPAL_LINUX_')}
            paths = [str(PROJECT / folder) for folder in ('src', 'tests', 'tools')]
            if env.get('PYTHONPATH'):
                paths.append(env['PYTHONPATH'])
            env.update(PYTHONPATH=os.pathsep.join(paths), SRANIPAL_LINUX_FRAME_DIR=tmp,
                       SRANIPAL_LINUX_RUST_LIBRARY=str(Path(tmp) / 'missing' / 'libsranipal_ffi.so'))
            result = subprocess.run([sys.executable, __file__, '--probe'], env=env,
                                    capture_output=True, text=True, timeout=35)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)


if __name__ == '__main__':
    if sys.argv[1:] == ['--probe']:
        python_host_probe()
    else:
        unittest.main()
