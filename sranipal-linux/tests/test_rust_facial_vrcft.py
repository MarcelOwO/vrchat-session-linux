"""Replay through the Rust producer, Python ViveSR host and real VRCFT module process."""
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.runtime_host import RuntimeHost
from test_rust_facial_runtime import ROOT, EXE, command, environment, expression_patterns, write_replay

MODULE = ROOT / 'build/vrcft-linux/SRanipalExtTrackingModule.dll'
APPLICATION = Path(os.environ.get('VRCFT_DIR', Path.home() / '.local/share/Steam/steamapps/common/VRCFaceTracking'))
SPEC = importlib.util.spec_from_file_location('vrcft_eye_trial', ROOT / 'tools/vrcft_eye_trial.py')
TRIAL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TRIAL)


@contextmanager
def replay(recording, directory, fps):
    with subprocess.Popen(command(recording, directory, '--hosted-input', '--replay-fps', str(fps)),
                          env=environment(directory), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, text=True) as producer:
        try:
            yield producer
        finally:
            if producer.poll() is None:
                producer.send_signal(signal.SIGINT)
                try:
                    producer.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    producer.kill()
                    producer.communicate()
                    raise


def result(producer):
    stdout, stderr = producer.communicate(timeout=3)
    if producer.returncode:
        raise RuntimeError(f'Rust facial replay exited {producer.returncode}: {stderr}')
    return json.loads(stdout)


def initialize_module(trial, host, directory, recording, neutral_image):
    # Keep a native producer active for Initial(3) while the external .NET
    # process starts. Only frames from the subsequent recording are scored.
    write_replay(recording, [neutral_image] * 85)
    with replay(recording, directory, 5) as producer:
        deadline = time.monotonic() + 15
        while not trial.initialized:
            if producer.poll() is not None:
                raise RuntimeError(f'Facial startup replay ended before module initialization: {result(producer)}')
            if time.monotonic() >= deadline:
                raise TimeoutError('VRCFaceTracking did not initialize from native facial frames')
            if trial.child is None:
                if host.facial_input_status()['delivered'] and read_live_frame('lip', directory=directory):
                    trial.start(directory)
            else:
                trial.poll()
            time.sleep(.003)
        producer.send_signal(signal.SIGINT)
        report = result(producer)
    if (not report['interrupted'] or report['metrics']['frames_published'] < 1 or
            any((directory / name).exists() for name in ('lip.frame', 'lip-v1.frame'))):
        raise AssertionError(f'Facial startup replay failed to release its frames: {report}')


def run_trial(directory):
    first, second = expression_patterns()
    frames = ([first] * 40 + [second] * 40) * 2
    recording = directory / 'input.bin'
    measured = directory / 'measured.bin'
    write_replay(measured, frames)
    service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
    host = RuntimeHost(service, external_face=True, external_face_input=True, announce=True)
    trial = TRIAL.ModuleLipTrial(MODULE, APPLICATION)
    host_snapshots = set()
    distinct = set()
    previous = None
    try:
        host.start(0, 0)
        initialize_module(trial, host, directory, recording, first * 0)
        # The native replay's canonical path identifies its camera to the host.
        measured.replace(recording)
        delivered_before = host.facial_input_status()['delivered']
        last_startup = host._hosted_facial.read(15)
        with replay(recording, directory, 35) as producer:
            deadline = time.monotonic() + 15
            while producer.poll() is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Rust facial replay trial timed out')
                frame = read_live_frame('lip', directory=directory, skip_identity=previous)
                if frame is not None:
                    previous = frame.identity
                    distinct.add(frame.data.frame)
                    trial.observe(frame)
                trial.poll()
                snapshot = host._hosted_facial.read(15)
                if snapshot is not None and (last_startup is None or snapshot.identity > last_startup.identity):
                    host_snapshots.add(snapshot.identity)
                time.sleep(.003)
            producer_report = result(producer)
        host_report = host.facial_input_status()
    finally:
        try:
            trial.close()
        finally:
            host.close()
    return {'vrcft': trial.report(), 'frames_published': producer_report['metrics']['frames_published'],
            'frames_expected': len(frames), 'observed_frame_sequences': len(distinct),
            'hosted_facial_inputs_delivered': host_report['delivered'] - delivered_before,
            'hosted_v2_predictor_snapshots': len(host_snapshots),
            'host_facial_callback_errors': host_report['callback_errors']}


@unittest.skipUnless(EXE.is_file(), 'Build the standalone Rust facial producer first')
@unittest.skipUnless(MODULE.is_file() and MODULE.with_name('libSRanipal.so').is_file(),
                     'Build the Linux VRCFaceTracking bridge first')
@unittest.skipUnless((APPLICATION/'VRCFaceTracking.ModuleProcess').is_file(),
                     'VRCFaceTracking.ModuleProcess is required for the real module integration check')
class RustFacialVrcftTests(unittest.TestCase):
    def test_native_replay_reaches_the_actual_vrcft_lip_module(self):
        with tempfile.TemporaryDirectory(prefix='srl-rust-vrcft-') as directory, \
                patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            report = run_trial(Path(directory))
        self.assertEqual(report['frames_published'], report['frames_expected'])
        self.assertGreater(report['observed_frame_sequences'], 26)
        self.assertGreater(report['hosted_facial_inputs_delivered'], 26)
        self.assertGreater(report['hosted_v2_predictor_snapshots'], 26, report)
        self.assertEqual(report['host_facial_callback_errors'], 0)
        self.assertEqual(len(report['vrcft']['compared_shapes']), 51)
        self.assertTrue(report['vrcft']['passed'], report)
        self.assertGreater(report['vrcft']['matched_jaw_open_span'], .08, report)


if __name__ == '__main__':
    unittest.main()
