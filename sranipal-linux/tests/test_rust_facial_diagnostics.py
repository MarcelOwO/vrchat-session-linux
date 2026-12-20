"""Query an offline Rust producer through the installed Linux diagnostics protocol."""
import json
from pathlib import Path
import signal
import socket
import stat
import subprocess
import tempfile
import time
import unittest

from sranipal_linux.eye_diagnostics import read_status
from sranipal_linux.lip_diagnostics import FacialDiagnosticsServer
from test_rust_facial_runtime import EXE, command, environment, expression_patterns, write_replay


@unittest.skipUnless(EXE.is_file(), 'Build sranipal-facial first')
class RustFacialDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.directory = root / 'frames'
        self.path = self.directory / 'face-diagnostics.sock'
        self.replay = root / 'input.bin'
        write_replay(self.replay, list(expression_patterns()) * 5)

    def start(self, *options):
        child = subprocess.Popen(command(self.replay, self.directory, *options),
                                 env=environment(self.directory), text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def finish():
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)
        self.addCleanup(finish)
        return child

    def wait_for(self, path, child):
        deadline = time.monotonic() + 5
        while not path.exists():
            if child.poll() is not None or time.monotonic() >= deadline:
                self.fail(f'Producer did not create {path.name} (exit {child.poll()})')
            time.sleep(.01)

    def test_existing_client_reads_changes_and_final_counters(self):
        child = self.start('--diagnostics', '--hosted-input', '--replay-fps', '10',
                           '--packing', 'swap-halves', '--hold-last-ms', '500')
        self.wait_for(self.path, child)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        # A bad request cannot change tracking state or poison a later client.
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(1)
            peer.connect(str(self.path))
            peer.sendall(b'BADQUERY')
            self.assertEqual(peer.recv(1), b'')
        counts = []
        until = time.monotonic() + 5
        while time.monotonic() < until:
            snap = read_status(directory=self.directory, module='face')
            counts.append(snap['frames_published'])
            if counts[-1] == 10:
                break
            time.sleep(.02)
        self.assertLess(counts[0], counts[-1])
        self.assertEqual(counts[-1], 10)
        self.assertEqual(snap['mode'], 'replay')
        self.assertEqual(snap['runtime_state'], 'running')
        self.assertEqual(snap['effective_packing'], 'swap-halves')
        self.assertEqual(snap['numeric_backend'], 'rust')
        self.assertEqual(snap['inference_backend'], 'rust')
        self.assertEqual(snap['facial_input']['published'], 10)
        self.assertEqual(snap['input_publication_errors'], 0)
        self.assertGreaterEqual(snap['snapshot_monotonic_ns'], snap['last_frame_monotonic_ns'])
        self.assertIsNone(snap['camera_reported_fps'])
        self.assertIsNone(snap['mean_capture_to_output_ms'])
        self.assertIsNone(snap['damaged_frames'])
        output, err = child.communicate(timeout=5)
        self.assertEqual(child.returncode, 0, err)
        summary = json.loads(output)
        self.assertEqual(snap['mean_tracker_processing_ms'], summary['mean_tracker_processing_ms'])
        for name, other in [('frames_published', 'frames_published'), ('pixel_changes', 'pixel_changes'),
                            ('dual_presence_samples', 'presence_samples'),
                            ('dual_presence_above_threshold', 'presence_above_threshold'),
                            ('dual_expression_gate_frames', 'expression_gate_frames')]:
            self.assertEqual(snap[name], summary['metrics'][other])
        self.assertFalse(self.path.exists())

    def test_default_off_conflict_and_interrupt_during_partial_query(self):
        child = self.start('--hold-last-ms', '1000')
        self.wait_for(self.directory / 'lip.frame', child)
        self.assertFalse(self.path.exists())
        child.send_signal(signal.SIGINT)
        _, err = child.communicate(timeout=3)
        self.assertEqual(child.returncode, 0, err)
        with FacialDiagnosticsServer(directory=self.directory) as owner:
            owner._publish_snapshot({'schema': 1, 'module': 'face', 'owner': 'python'})
            conflict = self.start('--diagnostics')
            conflict.communicate(timeout=3)
            self.assertNotEqual(conflict.returncode, 0)
            self.assertEqual(read_status(directory=self.directory, module='face')['owner'], 'python')
        child = self.start('--diagnostics', '--hold-last-ms', '3000')
        self.wait_for(self.path, child)
        with socket.socket(socket.AF_UNIX) as peer:
            peer.connect(str(self.path))
            peer.sendall(b'SR')
            child.send_signal(signal.SIGTERM)
            output, err = child.communicate(timeout=2)
            self.assertEqual(child.returncode, 0, err)
            self.assertTrue(json.loads(output)['interrupted'])
        self.assertFalse(self.path.exists())
