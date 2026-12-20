"""Use original Windows camera clients to calibrate a Rust-owned simulated USB tracker."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from sranipal_linux.calibration_results import CalibrationArchive
from sranipal_linux.tobii_commands import (
    calibration_point, calibration_point_from_htc, lens_configuration, lens_vectors_from_ipd,
)
from test_rust_eye_acquisition import fixture_binary
from test_standalone_sdk_clients import DEFAULT_HOST, standalone_host
from test_standalone_usb_calibration import captured, native_tracker
from verify_windows_standalone_calibration import observe_master
from verify_windows_standalone_eye_parameters import build_probe


def verify(sdk):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        hashes, env = build_probe(sdk, root)
        try:
            subprocess.run(['wineboot', '-i'], cwd=root, env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=80, check=True)
            with standalone_host(root / 'frames', alive_port=8101) as (_, (backend, alive)):
                with observe_master(root, backend) as (during_public, camera_gets), native_tracker(root):
                    client = subprocess.run([root / 'sr_runtime.exe', '8100', str(alive), '--device-calibration'],
                                            cwd=root, env=env, capture_output=True, text=True, timeout=40)
                    if client.returncode:
                        raise AssertionError(f'Windows camera exited {client.returncode}\n{client.stdout}\n{client.stderr}')
                    expected = ['device calibration acquire 1025 -3', 'device calibration path ViveSR_Client',
                                *[f'device calibration result {prop} 1 {status}' for prop, status in
                                  [(7, 0), (8, 0), (9, 0), (10, 1026), (10, 0), (11, 0), (12, 0)]],
                                'device calibration release 0']
                    actual = [line for line in client.stdout.splitlines() if line.startswith('device calibration ')]
                    if actual != expected:
                        raise AssertionError(actual)
                    if during_public or camera_gets != [dict(during_public=False, status=0)]:
                        raise AssertionError((during_public, camera_gets))
                    if not all((root / name).is_file() for name in ('before-calibration-acquire', 'after-calibration-acquire')):
                        raise AssertionError('Missing Windows SDK calibration initialization boundary')
        finally:
            subprocess.run(['wineserver', '-k'], env=env, timeout=15, check=False)
            subprocess.run(['wineserver', '-w'], env=env, timeout=15, check=True)

        requests = captured(root)
        opcodes = [m.opcode for m in requests]
        expected = [1470, 1010, 1060, 1031, 1031, 1070, 1020, 1100, 1230]
        if opcodes != expected or [m.message_id for m in requests] != list(range(8, 8+len(expected))):
            raise AssertionError([(m.message_id,m.opcode) for m in requests])
        commands = requests[:-2]
        expected_ipd = lens_configuration(1, *lens_vectors_from_ipd(.0625,backend='python'), backend='python').payload
        expected_point = calibration_point(1, calibration_point_from_htc((.25,-.5,1.),backend='python'), backend='python').payload
        if commands[0].payload != expected_ipd or any(m.payload != expected_point for m in commands[3:5]):
            raise AssertionError('USB IPD or HTC target payload differs from the Python reference')
        result = json.loads((root/'device-result.json').read_text())
        archive = root / 'profiles' / (hashlib.sha256(b'unit').hexdigest() + '.json')
        saved = CalibrationArchive.load(archive, device_identity='unit')
        if (saved.profile_id, saved.blob) != (45,b'native tracker calibration'):
            raise AssertionError('Retrieved profile changed before it reached the local archive')
        if not result['shutdown_acknowledged'] or result['calibration_session_unresolved']:
            raise AssertionError(result)
        return dict(sdk_sha256=hashes['SRanipal'], client_sha256=hashes['ViveSR_Client'],
                    original_eye_v2_initial_status=0, original_public_calibration_status=1025,
                    master_requests_during_public_acquire=during_public, camera_gets=camera_gets,
                    original_camera_client_log=actual, calibration_usb_opcodes=opcodes[:-2], archive_id=saved.profile_id,
                    request_ids=[m.message_id for m in commands],
                    request_sha256=hashlib.sha256(b''.join(m.encode(backend='python') for m in commands)).hexdigest(),
                    all_observed_usb_opcodes=opcodes, native_acquisition=result)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sdk_directories',nargs='+',type=Path)
    args = parser.parse_args()
    print(json.dumps(dict(scope='Original Windows clients, standalone Rust SDK host and native Rust eye producer on simulated USB',
                          hardware_tested=False, host_sha256=hashlib.sha256(DEFAULT_HOST.read_bytes()).hexdigest(),
                          native_acquisition_fixture_sha256=hashlib.sha256(fixture_binary().read_bytes()).hexdigest(),
                          trials=[verify(directory.resolve()) for directory in args.sdk_directories]),indent=2))
