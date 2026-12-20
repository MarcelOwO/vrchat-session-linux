"""Observe an acknowledged native eye shutdown with facial tracking still publishing."""
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_shutdown import FIRST_ID, reply, sdk_snapshot
from test_rust_eye_stream import EXE, exchange
from test_rust_eye_stream_vrcft import send
from test_rust_joint_reconnect_vrcft import APPLICATION, MODULE, TRIAL, JointReconnectTrial


class JointShutdownTrial(JointReconnectTrial):
    def __init__(self):
        super().__init__()
        self.handshakes = self.initializations = 0
        self.update_requested_at = None

    def _send(self, kind, payload=b''):
        if kind == TRIAL.HANDSHAKE:
            self.handshakes += 1
        elif kind == TRIAL.INIT:
            self.initializations += 1
        elif kind == TRIAL.UPDATE:
            self.update_requested_at = time.monotonic()
        super()._send(kind, payload)

    def match_update(self, body):
        if self.phase == 'original':
            eyes, _ = self.read_update(body)
            if TRIAL._INVALID in eyes:
                return
        # Exclude a queued reply that arrives after expiry but answers a poll
        # from before expiry. Include every reply to a later request.
        if self.phase == 'disconnected' and self.update_requested_at < self.gap_started + .5:
            return
        super().match_update(body)


@enrolled_eye_sdk
def verify(directory):
    check = unittest.TestCase()
    trial = JointShutdownTrial()
    command = [EXE, '--frame-dir', directory, '--channel', '3', '--association', 'wearable-only',
               '--subscribed-streams', '0x505,0x50b', '--next-request-id', str(FIRST_ID),
               '--sync-interval-ms', '.001']
    env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
    env.update(SRANIPAL_LINUX_FRAME_DIR=str(directory), SRANIPAL_LINUX_HID_NODE='frame')
    with patch.dict(os.environ, env, clear=True), subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as producer:
        sdk = C.CDLL(str(MODULE.with_name('libSRanipal.so')))
        try:
            while (message := trial.next_event(directory, True)) is not None:
                output = send(producer, message, 12000)
                check.assertEqual(len(output['sequences']), 1)
            check.assertTrue(trial.initialized)
            check.assertGreaterEqual(len(trial.generation['original']), 16)
            for kind in (0, 2):
                check.assertEqual(sdk.Initial(kind, None), 0)
            latest = read_live_frame('eye', directory=directory)
            check.assertIsNotNone(latest)
            sequence = latest.data.frame_sequence
            before = sdk_snapshot(sdk)
            check.assertEqual(before, dict(eye_status=2, getters_v1_v2=[[0, sequence], [0, sequence]]))
            peer = trial.peer

            def turn(**kwargs):
                return exchange(producer, dict(now_us=time.monotonic_ns() // 1000, **kwargs))

            for row in ({'stop': True}, {'usb_hex': reply().hex()}):
                pending = turn(**row)
                check.assertEqual(pending['shutdown'], 'waiting')
                check.assertEqual(len(pending['writes']), 1)
                check.assertFalse(pending['transport_closed'] or pending['channel_closed'])
                check.assertEqual(sdk_snapshot(sdk), before)
                trial.poll()

            closed = turn(usb_hex=reply(FIRST_ID + 1).hex())
            check.assertEqual((closed['shutdown'], closed['writes']), ('closed', []))
            check.assertTrue(closed['channel_closed'] and closed['transport_closed'])
            after = sdk_snapshot(sdk)
            check.assertEqual(after, dict(eye_status=0, getters_v1_v2=[[13, None], [13, None]]))
            frame_age_ms = (time.monotonic_ns() - latest.published_monotonic_ns) / 1e6
            check.assertLess(frame_age_ms, 500, 'direct SDK read must precede expiry of the last frame')
            check.assertEqual(producer.wait(timeout=4), 0)

            trial.disconnected(directory)
            check.assertEqual(trial.expired_gap_updates, trial.invalidated_gap_updates)
            check.assertGreater(trial.expired_gap_updates, 0)
            check.assertIs(trial.child, trial.process)
            check.assertIsNone(trial.child.poll())
            check.assertEqual((trial.peer, trial.handshakes, trial.initializations), (peer, 1, 1))
        finally:
            try:
                trial.close()
            finally:
                for kind in (0, 2):
                    sdk.Release(kind)
                if producer.poll() is None:
                    producer.kill()

    check.assertTrue(trial.report()['passed'], trial.report())
    facial = {}
    for key, phase in [('original', 'streaming'), ('disconnected', 'after_shutdown')]:
        samples = trial.matched_jaw[key]
        check.assertGreaterEqual(len(samples), 3)
        jaw = sorted({value for _, value in samples})
        check.assertEqual(jaw, [.125, .75])
        facial[phase] = dict(distinct_fresh_samples=len(samples), jaw_open_values=jaw)
    binaries = {'stream': EXE, 'module': MODULE, 'sdk': MODULE.with_name('libSRanipal.so'),
                'module_process': APPLICATION / 'VRCFaceTracking.ModuleProcess'}
    return dict(scope='Isolated VRCFaceTracking module process, simulated native eye USB and synthetic facial SDK frames.',
                sha256={name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in binaries.items()},
                hardware_tested=False, same_module_process_and_peer=True, handshakes=trial.handshakes,
                module_initializations=trial.initializations, module_teardown_acknowledged=trial.teardown,
                distinct_binocular_samples_before_stop=len(trial.generation['original']),
                sdk_before_and_while_waiting=before, sdk_after_final_ack=after,
                age_of_last_eye_frame_at_post_ack_sdk_read_ms=frame_age_ms,
                module_poll_window_after_final_ack_seconds=trial.gap_seconds,
                module_responses_to_polls_after_500ms=trial.expired_gap_updates,
                all_eight_eye_fields_invalid_in_those_responses=trial.invalidated_gap_updates,
                facial_values_compared_per_match=len(TRIAL.ModuleLipTrial.shapes),
                fresh_joint_facial_matches=facial)


@unittest.skipUnless(EXE.is_file() and MODULE.is_file() and MODULE.with_name('libSRanipal.so').is_file()
                     and (APPLICATION / 'VRCFaceTracking.ModuleProcess').is_file(),
                     'Build Rust eye streaming and the module, and install VRCFaceTracking')
class JointShutdownTests(unittest.TestCase):
    def test_facial_updates_continue_after_acknowledged_eye_stop(self):
        with tempfile.TemporaryDirectory(prefix='srl-joint-stop-') as temp:
            verify(Path(temp))


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        with tempfile.TemporaryDirectory(prefix='srl-joint-stop-') as temp:
            print(json.dumps(verify(Path(temp)), indent=2))
    else:
        unittest.main()
