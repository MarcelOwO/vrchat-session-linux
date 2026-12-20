"""Cross-process ownership of facial-input.sock across abnormal producer exits."""
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import numpy as np

from sranipal_linux.facial_input import FacialInputServer
from test_rust_facial_runtime import EXE, command, environment, write_replay


@unittest.skipUnless(EXE.is_file(), 'Build sranipal-facial first')
class RustFacialEndpointTests(unittest.TestCase):
    def test_python_and_rust_reclaim_each_others_socket_after_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / 'frames'
            replay = root / 'input.bin'
            write_replay(replay, [np.zeros((400, 800), dtype=np.uint8)])
            launch = command(replay, directory, '--hosted-input', '--hold-last-ms', '5000')
            env = environment(directory)
            socket_path = directory / 'facial-input.sock'
            lock_path = directory / '.facial-input.sock.lock'

            # Check that Rust honors flock while Python owns it, then let a
            # separate Python owner exit abruptly with only its record behind.
            python_owner = FacialInputServer('reference', directory).start()
            try:
                before = lock_path.read_bytes()
                failed = subprocess.run(launch, capture_output=True, text=True, env=env, timeout=10)
                self.assertNotEqual(failed.returncode, 0)
                self.assertEqual(lock_path.read_bytes(), before)
                self.assertEqual(before, python_owner._socket_record(socket_path.lstat()))
            finally:
                python_owner.close()
            crashed = '''
import os, sys
from sranipal_linux.facial_input import FacialInputServer
server = FacialInputServer('crashed', sys.argv[1]).start()
os._exit(29)
'''
            result = subprocess.run([sys.executable, '-c', crashed, directory],
                                    capture_output=True, text=True, env=env, timeout=10)
            self.assertEqual(result.returncode, 29, result.stderr)
            stale = lock_path.read_bytes()
            self.assertEqual(stale, python_owner._socket_record(socket_path.lstat()))
            rust = subprocess.Popen(launch, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, env=env)
            try:
                deadline = time.monotonic() + 8
                while not (directory / 'lip.frame').is_file():
                    if rust.poll() is not None:
                        self.fail(f'Rust stopped before publishing: {rust.communicate()}')
                    if time.monotonic() >= deadline:
                        self.fail('Rust did not recover the recorded Python socket')
                    time.sleep(.005)
                self.assertNotEqual(lock_path.read_bytes(), stale)
                self.assertEqual(lock_path.read_bytes(), python_owner._socket_record(socket_path.lstat()))
                other = FacialInputServer('overlap', directory)
                try:
                    with self.assertRaises(BlockingIOError):
                        other.start()
                finally:
                    other.close()
            finally:
                if rust.poll() is None:
                    rust.kill()
                rust.communicate(timeout=3)
            self.assertEqual(rust.returncode, -9)
            # Kernel dropped both process locks. Frame files can still be
            # present; acquire only the socket here, just like a Python host.
            self.assertTrue(socket_path.is_socket())
            recovered = FacialInputServer('recovered', directory).start()
            try:
                self.assertEqual(lock_path.read_bytes(), recovered._socket_record(socket_path.lstat()))
                self.assertTrue(recovered.snapshot()['running'])
            finally:
                recovered.close()
            self.assertFalse(socket_path.exists())
            self.assertTrue(lock_path.is_file())
