"""Compare live host-arrival expiry with the Python eye service on the same USB bytes."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_rust_eye_stream import ASSETS, EXE, exchange, payload, python_session, wire
from test_rust_eye_replay import FRAME_SIZE, compare_payload, gaze, image


def run_age_case(check, mode):
    latest = mode == 'latest-image'
    parameter = 'max_image_age' if latest else 'max_match_age'
    flag = '--max-image-age-ms' if latest else '--max-match-age-ms'
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        native, reference = root/'rust', root/'python'
        args = [EXE, '--channel', '3', '--association', mode, flag, '125',
                '--sync-interval-ms', '10000', '--frame-dir', native, '--assets', ASSETS]
        with python_session(reference, mode, sync_interval=10., max_clock_age=None,
                            **{parameter: .125}) as (service, transport), subprocess.Popen(
                    args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            output = []
            last = None

            def turn(at, packet, sample=None):
                nonlocal last
                transport.now, transport.sample, transport.data = at, sample, packet
                frames = service.step(transport.seconds() + .08)
                check.assertIsNone(transport.sample)
                check.assertIsNone(transport.data)
                last = exchange(child, {'now_us':at, 'sample':sample, 'usb_hex':packet.hex()})
                check.assertEqual(last['sequences'], [f.frame_sequence for f in frames])
                for key in ('expired_image_samples', 'expired_match_samples'):
                    check.assertEqual(last[key], getattr(service.runtime, key), key)
                check.assertEqual(last['expired_partial_images'], service.session.limited_images.expired_pending_images)
                output.extend(last['sequences'])
                if frames:
                    py, _ = payload(reference)
                    rust, _ = payload(native)
                    compare_payload(check, rust, py[:FRAME_SIZE], py[FRAME_SIZE:])

            def send(at, message):
                raw = wire(message)
                for i in range(0, len(raw), 16000):
                    turn(1_000_000+at, raw[i:i+16000])

            def eye(at, side, seq):
                send(at, image(side, seq, 1)[0])

            def look(at, seq):
                send(at, gaze(seq, 0)[0])

            try:
                turn(1_000_000, b'', [1_000_000, 987_655, 1_000_000])
                if latest:
                    eye(10_000, 0, 2)
                    eye(90_000, 1, 2)
                    look(135_000, 10)       # Oldest half is exactly 125 ms old.
                    look(135_001, 11)       # Newest is fresh, older half expired.
                    eye(200_000, 1, 4)
                    eye(400_000, 0, 4)      # First half expired before pair formation.
                    look(400_000, 12)
                    eye(410_000, 1, 4)
                    look(410_000, 13)
                    check.assertEqual(output, [10, 13])
                    check.assertEqual(last['expired_image_samples'], 1)
                    check.assertEqual(last['expired_partial_images'], 1)
                else:
                    look(10_000, 2)
                    eye(135_000, 0, 2)
                    eye(140_000, 1, 2)      # Pending wearable expired.
                    look(150_000, 2)         # Same pair now matches fresh wearable.
                    look(275_000, 2)         # Completed ID suppresses at boundary.
                    look(275_001, 2)
                    eye(276_000, 0, 2)
                    eye(277_000, 1, 2)      # Reuse of the expired completed ID.
                    eye(400_000, 1, 4)
                    eye(480_000, 0, 4)
                    look(525_001, 4)         # An older half expires in the pair cache.
                    eye(530_000, 1, 4)
                    eye(531_000, 0, 4)
                    check.assertEqual(output, [2, 2, 4])
                    check.assertEqual(last['expired_match_samples'], 2)
                    check.assertEqual(last['expired_partial_images'], 0)
                check.assertTrue(exchange(child, {'disconnect':True})['disconnected'])
                child.stdin.close()
                check.assertEqual(child.wait(timeout=4), 0)
            finally:
                if child.poll() is None:
                    child.kill()


@unittest.skipUnless(EXE.is_file(), 'Build sranipal-eye-stream first')
class EyeStreamAgeTests(unittest.TestCase):
    def test_latest_and_matching_component_ages(self):
        for mode in ('latest-image', 'matching-frame-id'):
            with self.subTest(mode=mode):
                run_age_case(self, mode)


if __name__ == '__main__':
    unittest.main()
