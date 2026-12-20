"""Cross-backend SDK port discovery through temporary, locked port records."""
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import select
import socket
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.runtime_host import RuntimeHost, _announce_ports
from sranipal_linux.rust_library import default_library
from test_rust_host_registry_clients import open_sdk
from test_rust_hosted_eye_prediction import SDK, private_runtime


def record(ports):
    return struct.pack('<8sHH', b'SRPORT01', *ports)


def ready_service():
    return SimpleNamespace(state=SimpleNamespace(value='streaming'))


@unittest.skipUnless(default_library().is_file(), 'Build the release Rust SDK announcement first')
class RustPortAnnouncementTests(unittest.TestCase):
    def assert_locked(self, reader):
        with self.assertRaises(BlockingIOError):
            fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def assert_unlocked(self, reader):
        fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(reader, fcntl.LOCK_UN)

    def test_python_and_rust_replace_each_others_announcement_without_retiring_the_new_lease(self):
        from sranipal_linux.rust_master_transport import RustMasterTransport
        native = RustMasterTransport().announce
        old_ports, new_ports = (0x1234, 0xabcd), (0xfffe, 0x8001)
        for family in ('eye', 'lip'):
            for previous, replacement in ((_announce_ports, native), (native, _announce_ports)):
                with self.subTest(family=family, first=previous.__name__), tempfile.TemporaryDirectory() as tmp, ExitStack() as owned:
                    root = Path(tmp)
                    owned.enter_context(private_runtime(root))
                    original = owned.enter_context(ExitStack())
                    original.enter_context(previous(family, old_ports))
                    path = root / (family + '.ports')
                    old_reader = owned.enter_context(path.open('rb'))
                    self.assertEqual(old_reader.read(), record(old_ports))
                    self.assert_locked(old_reader)
                    current = owned.enter_context(ExitStack())
                    current.enter_context(replacement(family, new_ports))
                    new_reader = owned.enter_context(path.open('rb'))
                    self.assertEqual(new_reader.read(), record(new_ports))
                    self.assertNotEqual(os.fstat(old_reader.fileno()).st_ino, os.fstat(new_reader.fileno()).st_ino)
                    self.assert_locked(old_reader)
                    self.assert_locked(new_reader)
                    original.close()
                    self.assert_unlocked(old_reader)
                    self.assertEqual(path.read_bytes(), record(new_ports))
                    self.assert_locked(new_reader)
                    self.assertEqual(set(root.iterdir()), {path})
                    current.close()
                    self.assert_unlocked(new_reader)

    def test_native_announcement_creates_default_and_explicit_frame_directories(self):
        from sranipal_linux.rust_master_transport import RustMasterTransport
        ports = (22401, 22402)
        native = RustMasterTransport()
        with tempfile.TemporaryDirectory() as tmp, private_runtime(Path(tmp)):
            del os.environ['SRANIPAL_LINUX_FRAME_DIR']
            for override in (None, Path(tmp) / 'custom' / 'frames'):
                directory = override or Path(tmp) / 'sranipal-linux'
                if override is not None:
                    os.environ['SRANIPAL_LINUX_FRAME_DIR'] = str(override)
                self.assertFalse(directory.exists())
                with native.announce('eye', ports):
                    self.assertEqual(directory.stat().st_mode & 0o022, 0)
                    path = directory / 'eye.ports'
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(path.read_bytes(), record(ports))
                    with path.open('rb') as reader:
                        self.assert_locked(reader)

    def test_failed_record_replacement_removes_temporary_file_and_allows_retry(self):
        from sranipal_linux.rust_master_transport import RustMasterTransport
        native = RustMasterTransport()
        with tempfile.TemporaryDirectory() as tmp, private_runtime(Path(tmp)):
            root = Path(tmp)
            destination = root / 'lip.ports'
            destination.mkdir()
            with self.assertRaises(OSError):
                with native.announce('lip', (123, 456)):
                    self.fail('Publication unexpectedly replaced a directory')
            self.assertEqual(set(root.iterdir()), {destination})
            destination.rmdir()
            with native.announce('lip', (123, 456)):
                self.assertEqual(destination.read_bytes(), record((123, 456)))

    def test_failed_announcement_releases_both_native_listeners(self):
        from sranipal_linux.rust_master_transport import RustMasterTransport
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as owned:
            root = Path(tmp)
            owned.enter_context(private_runtime(root))
            announce = owned.enter_context(patch.object(RustMasterTransport, 'announce', autospec=True,
                                                        side_effect=RustMasterTransport.announce))
            directory = root / 'frames'
            directory.mkdir()
            directory.chmod(0o770)
            owned.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(directory)))
            host = RuntimeHost(ready_service(), announce=True, transport_backend='rust')
            owned.callback(host.close)
            with socket.socket() as master, socket.socket() as alive:
                for sock in (master, alive):
                    sock.bind(('127.0.0.1', 0))
                ports = master.getsockname()[1], alive.getsockname()[1]
            with self.assertRaises(PermissionError):
                host.start(*ports)
            self.assertIsNone(host.ports)
            self.assertEqual(list(directory.iterdir()), [])
            directory.chmod(0o700)
            self.assertEqual(host.start(*ports), ports)
            self.assertEqual((directory / 'eye.ports').read_bytes(), record(ports))
            self.assertEqual(announce.call_count, 2)

    @unittest.skipUnless(SDK.is_file(), 'Build the Linux SRanipal SDK first')
    def test_compiled_sdk_ignores_reused_ports_after_native_announcer_dies(self):
        from sranipal_linux.rust_master_transport import RustMasterTransport
        child_program = """
import json, signal
from types import SimpleNamespace
from sranipal_linux.runtime_host import RuntimeHost
host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), announce=True, transport_backend='rust')
print(json.dumps(host.start(0, 0)), flush=True)
signal.pause()
"""
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as owned:
            root = Path(tmp)
            owned.enter_context(private_runtime(root))
            sdk = open_sdk()
            sdk.SRanipalLinux_DestroyRuntimeConnection()
            owned.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)
            self.assertEqual(sdk.CreateRuntimeConnection(), -3)
            with subprocess.Popen([sys.executable, '-c', child_program], stdin=subprocess.DEVNULL, text=True,
                                  stdout=subprocess.PIPE, cwd=Path(__file__).resolve().parents[1]) as child:
                try:
                    self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                    ports = tuple(json.loads(child.stdout.readline()))
                    path = root / 'eye.ports'
                    self.assertEqual(path.read_bytes(), record(ports))
                    self.assertEqual(sdk.CreateRuntimeConnection(), 0)
                    self.assertEqual(sdk.SRanipalLinux_DestroyRuntimeConnection(), 0)
                finally:
                    child.kill()
                    child.wait(timeout=5)
            # Recycle both TCP ports. The stale record still contains the correct
            # addresses, so only the lease distinguishes a discoverable producer.
            restarted = RuntimeHost(ready_service(), announce=False, transport_backend='rust')
            owned.callback(restarted.close)
            self.assertEqual(restarted.start(*ports), ports)
            with path.open('rb') as stale:
                self.assertEqual(stale.read(), record(ports))
                self.assert_unlocked(stale)
            self.assertEqual(sdk.CreateRuntimeConnection(), -3)
            self.assertEqual(restarted.context_count, 0)
            with RustMasterTransport().announce('eye', ports):
                self.assertEqual(sdk.CreateRuntimeConnection(), 0)
                self.assertEqual(restarted.context_count, 1)
                self.assertEqual(sdk.SRanipalLinux_DestroyRuntimeConnection(), 0)
