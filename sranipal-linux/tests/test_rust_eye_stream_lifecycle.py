"""Check stream ownership at the executable boundary using synthetic input."""
from contextlib import contextmanager
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from sranipal_linux.frame_lease import FrameLease
from test_rust_eye_stream import EXE, exchange, gaze, wire


@contextmanager
def running(directory):
    command = [str(EXE), '--channel', '3', '--association', 'wearable-only',
               '--frame-dir', str(directory)]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)


def start_frame():
    now = time.monotonic_ns() // 1000
    return {'now_us': now, 'sample': [now, now - 100, now + 4],
            'usb_hex': wire(gaze(44, 0)[0]).hex()}


@unittest.skipUnless(EXE.is_file(), 'Build the Rust eye stream executable')
class StreamLifecycleTests(unittest.TestCase):
    def assert_released(self, directory):
        self.assertFalse((directory / 'eye.frame').exists())
        with FrameLease(('eye',), directory=directory):
            pass

    def test_clock_only_turn_preserves_queued_usb_until_the_next_poll(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with running(directory) as child:
                command = start_frame()
                command['deadline_us'] = command['now_us'] + 2
                clock_turn = exchange(child, command)
                self.assertEqual(clock_turn['sequences'], [])
                self.assertFalse(clock_turn['polled'])
                self.assertEqual(clock_turn['clock_outcome'], 'accepted')
                self.assertFalse((directory / 'eye.frame').exists())
                result = exchange(child, {'now_us': command['sample'][2]})
                self.assertTrue(result['polled'])
                self.assertIsNone(result['clock_outcome'])
                self.assertEqual(result['sequences'], [44])
                self.assertTrue((directory / 'eye.frame').is_file())
                child.stdin.close()
                self.assertEqual(child.wait(timeout=3), 0, child.stderr.read())
            self.assert_released(directory)

    def test_sigterm_during_an_unfinished_line_releases_the_current_frame(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with running(directory) as child:
                self.assertEqual(exchange(child, start_frame())['sequences'], [44])
                self.assertTrue((directory / 'eye.frame').exists())
                child.stdin.write('{"now_us":')
                child.stdin.flush()
                child.terminate()
                self.assertEqual(child.wait(timeout=3), 0, child.stderr.read())
            self.assert_released(directory)

    def test_truncated_usb_input_on_eof_fails_and_releases_the_current_frame(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with running(directory) as child:
                command = start_frame()
                exchange(child, command)
                exchange(child, {'now_us': command['sample'][2], 'usb_hex': '0800'})
                child.stdin.close()
                self.assertNotEqual(child.wait(timeout=3), 0)
                self.assertTrue(child.stderr.read().strip())
            self.assert_released(directory)
