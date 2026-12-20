"""Drive the native producer and host with the two original Windows eye SDKs under Wine."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from test_rust_eye_replay import EXE, capture, gaze, image
from test_rust_eye_replay_vrcft import replay
from test_standalone_sdk_clients import DEFAULT_HOST, ROOT, standalone_host

with patch.object(sys, 'path', [str(ROOT / 'tools'), *sys.path]):
    from verify_windows_runtime_peer import build_probe


def recording():
    yield image(0, 1, 1)
    yield image(1, 1, 1)
    for i in range(1, 6001):
        yield gaze(i, 0)


def verify(sdk, trace):
    cases = [case for case in trace['setter_cases'] if case['selector'] == 2]
    initial = struct.pack('>d', trace['initial_factor']).hex()
    # This capture supplies both pupil positions at (0.5, 0.5).
    expected = ['gaze initial 0', f'gaze default 0 {initial}', 'gaze calibration-needed 0 0']
    current = initial
    for case in cases:
        if case['status'] == 0:
            current = case['argument_bits']
        expected.append(f"gaze set-get {case['status']} 0 {current}")
    expected.append('gaze release 0')
    inputs = ''.join(case['argument_bits'] + '\n' for case in cases)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        hashes, env = build_probe(sdk, root)
        data = root / 'eye.events'
        data.write_bytes(capture(recording(), 'htc-buffer'))
        observed = {}
        try:
            for version in (1, 2):
                # Each new producer starts with the original default factor.
                directory = root / f'frames-{version}'
                with standalone_host(directory, master_port=8100, alive_port=8101) as (_, ports), \
                        replay(directory, data, 20) as producer:
                    deadline = time.monotonic() + 10
                    while not (directory / 'eye.frame').exists():
                        if producer.poll() is not None or time.monotonic() >= deadline:
                            raise RuntimeError('Native eye replay did not publish its first frame')
                        time.sleep(.01)
                    probe = subprocess.run([root/'sr_runtime.exe', *map(str, ports), f'--gaze-v{version}'],
                                           cwd=root, env=env, input=inputs, capture_output=True,
                                           text=True, timeout=80)
                    lines = [s for s in probe.stdout.splitlines() if s.startswith('gaze ')]
                    # A fresh Windows profile has no user agreement for the legacy initialiser.
                    # Both SDK builds expose the same public gaze-parameter functions after v2 startup.
                    wanted = expected if version == 2 else ['gaze initial 1035']
                    wanted_exit = 0 if version == 2 else 1
                    if probe.returncode != wanted_exit or lines != wanted:
                        raise AssertionError(f'Windows v{version}: {probe.returncode}\n{probe.stdout}\n{probe.stderr}'
                                             f'\nExpected {wanted!r}, exit {wanted_exit}')
                    observed[f'v{version}'] = lines
        finally:
            subprocess.run(['wineserver', '-k'], env=env, timeout=15, check=False)
            subprocess.run(['wineserver', '-w'], env=env, timeout=15, check=True)
    return {'sdk_sha256': hashes['SRanipal'], 'client_sha256': hashes['ViveSR_Client'],
            'setter_getter_pairs_after_eye_v2_initialization': len(cases), 'observed': observed}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sdk_directories', nargs='+', type=Path)
    args = parser.parse_args()
    reference = ROOT / 'tests/fixtures/gaze-sensitivity.json'
    trace = json.loads(reference.read_text())
    print(json.dumps({'scope': 'Public gaze parameter calls compared with the original camera trace, and '
                               'calibration-needed status for centered synthetic pupils. Fresh Wine user profiles.',
                      'sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                 for p in (reference, DEFAULT_HOST, EXE)},
                      'trials': [verify(sdk, trace) for sdk in args.sdk_directories]}, indent=2))
