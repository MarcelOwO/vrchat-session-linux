"""Send a public SDK clock request through the native host to a simulated USB tracker."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_rust_eye_acquisition import acquired_eye_frames, fixture_binary
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, ask, receive, standalone_host, stop_client


def clock_trial(check, legacy):
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        root = Path(temp)
        frames = root / 'frames'
        stack.enter_context(standalone_host(frames))
        reader = root / 'client'
        reader.mkdir(mode=0o700)
        os.link(frames / 'eye.ports', reader / 'eye.ports')
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(SRANIPAL_LINUX_FRAME_DIR=str(reader), SRANIPAL_LINUX_HID_NODE='frame',
                   HOME=temp, XDG_RUNTIME_DIR=temp)
        client = subprocess.Popen([sys.executable, Path(__file__).with_name('test_standalone_timesync.py'),
                                   '--sdk-peer'], env=env, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
        stack.callback(stop_client, client)
        check.assertEqual(receive(client), 'ready')
        samples = [(i, 8192) for i in range(1, 41)]
        with acquired_eye_frames(root, samples, legacy=legacy) as sequences, ThreadPoolExecutor(1) as calls:
            status = None
            for seq in sequences:
                if seq == 1:
                    check.assertEqual(ask(client, 'initialize'), 0)
                    pending = calls.submit(ask, client, 'sync')
                elif status is None:
                    # Release this captured frame even while the SDK is waiting.
                    # The real acquisition loop services the request on its next turn.
                    try:
                        status = pending.result(timeout=.01)
                    except TimeoutError:
                        pass
            check.assertEqual(pending.result(timeout=2), 0)
        check.assertEqual(ask(client, 'sync'), 1023)
        check.assertEqual(ask(client, 'release'), 0)
        check.assertEqual([f.name for f in reader.iterdir()], ['eye.ports'])
        io = json.loads((root / 'usbfs.json').read_text())
        acquisition = json.loads((root / 'result.json').read_text())
        # Channel setup uses four transfers; the final USB control closes it.
        sampling = io['vendor_control_type_and_request'][4:-1]
        count = sampling.count([0xc1, 0x45 if legacy else 0x46])
        check.assertGreaterEqual(count, 2)
        check.assertTrue(acquisition['shutdown_acknowledged'])
        check.assertEqual(acquisition['frames_published'], len(samples))
        return {'clock_method': acquisition['clock_method'], 'sampling_reads': count,
                'sdk_status': 0, 'sdk_status_after_stop': 1023,
                'frames_published': len(samples), 'shutdown_acknowledged': True}


@unittest.skipUnless(SDK.is_file() and DEFAULT_HOST.is_file() and shutil.which('cargo'),
                     'Build the native host and SDK and install Cargo')
class NativeClockSdkTests(unittest.TestCase):
    def test_both_usb_methods_complete_the_remote_sdk_request(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                clock_trial(self, legacy)


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps({'scope': 'Ports-only Linux SDK, native host and native acquisition using synthetic USB',
                          'hardware_tested': False,
                          'runs': [clock_trial(unittest.TestCase(), legacy) for legacy in (False, True)],
                          'sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                     for p in (DEFAULT_HOST, SDK, fixture_binary())}}, indent=2))
    else:
        unittest.main()
