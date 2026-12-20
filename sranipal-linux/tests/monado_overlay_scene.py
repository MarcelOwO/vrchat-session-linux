"""Framebuffer checks in the private Simulated HMD started by verify_monado_overlay.sh."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import sys
import subprocess
import time

import numpy as np

from sranipal_linux.calibration_targets import UNITY_TO_OPENVR_AXES, WINDOWS_FIVE_TARGETS, WINDOWS_FOCUS_DIAMETER
from sranipal_linux.openxr_calibration_presenter import OpenXRCalibrationPresenter
from monado_label_orientation import verify_fit_label


BUILD = Path('/project/build/native')
HELPER = BUILD / 'sranipal-linux-openxr-overlay'


def wait_for(read, description, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        if value is not None and value is not False:
            return value
        time.sleep(.04)
    raise RuntimeError(f'Timed out waiting for {description}')


@contextlib.contextmanager
def service(command):
    # Both Monado and HelloXR expect pollable stdin. Keep their write ends open.
    with Path('/tmp', Path(command[0]).name + '.log').open('w+') as log:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=log, stderr=log)
        try:
            yield
        except BaseException:
            log.seek(0)
            print(log.read()[-3000:], file=sys.stderr)
            raise
        finally:
            process.stdin.close()
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def client_states(device="Simulated HMD"):
    text = subprocess.check_output(['monado-ctl'], text=True, timeout=3)
    if f'"{device}"' not in text:
        raise RuntimeError(f'Monado did not select the {device}')
    result = {}
    for line in text.split('Devices:', 1)[0].splitlines():
        if '\tid: ' in line:
            fields = {k: int(v) for k, v in re.findall(r'(\w+): (-?\d+)', line)}
            result[line.rsplit('\t', 1)[-1]] = fields
    return result


def primary_state(device="Simulated HMD"):
    state = client_states(device).get('HelloXR')
    if state and (state['act'], state['disp'], state['foc'], state['ovly']) == (1, 1, 1, 0):
        return state
    return None


def framebuffer():
    data = Path('/tmp/fb/Xvfb_screen0').read_bytes()
    h = struct.unpack_from('>25I', data)
    # XWD header, colormap, then little-endian XRGB8888 packed scanlines.
    if (h[1:4], h[7], h[11], h[14:17]) != ((7, 2, 24), 0, 32, (0xff0000, 0xff00, 0xff)):
        raise RuntimeError('Unexpected Xvfb framebuffer format')
    pixels = np.ndarray((h[5], h[4], 4), np.uint8, data, h[0] + h[19] * 12, (h[12], 4, 1))
    return pixels[:, :, :3]


def primary_background():
    image = framebuffer()
    center_color = image[image.shape[0] // 4, image.shape[1] // 4]
    if center_color.min() > 20 and center_color.max() < 190 and np.all(image == center_color, axis=2).mean() > .5:
        return center_color.copy()
    return None


def dots(background):
    image = framebuffer()
    if np.all(image == background, axis=2).mean() < .5:
        return None
    centers = []
    for eye in np.hsplit(image, 2):
        y, x = np.nonzero(np.min(eye, axis=2) > 200)
        if len(x) == 0:
            centers.append(None)
        elif len(x) >= 4 and np.ptp(x) <= 10 and np.ptp(y) <= 10:
            centers.append((round(float(x.mean()), 2), round(float(y.mean()), 2)))
        else:
            return None
    return centers


def visible_pair(background):
    centers = dots(background)
    if centers and all(centers):
        return centers
    return None


def verify_pixels():
    before = wait_for(primary_state, 'focused HelloXR primary')
    background = wait_for(primary_background, 'rendered HelloXR scene')
    wait_for(lambda: dots(background) == [None, None], 'initial primary scene without calibration dots')
    records = []
    with OpenXRCalibrationPresenter(coordinate_map=UNITY_TO_OPENVR_AXES, width_meters=WINDOWS_FOCUS_DIAMETER,
                                    command=[str(HELPER)]) as presenter:
        states = client_states()
        overlay = states['SRanipal Linux calibration overlay']
        if (overlay['act'], overlay['disp'], overlay['ovly'], overlay['z']) != (1, 1, 1, 100) or primary_state() != before:
            raise RuntimeError(f'Overlay and foreground app did not coexist: {states}')
        reading = presenter.read_ipd()
        if reading.property_error != 0 or not .062 < reading.value < .064:
            raise RuntimeError(f'Unexpected simulated stereo IPD {reading}')
        for index, point in enumerate(WINDOWS_FIVE_TARGETS):
            presenter.present(point, index, len(WINDOWS_FIVE_TARGETS))
            pair = wait_for(lambda: visible_pair(background), f'target {index + 1} in both eyes')
            if not 2 < pair[0][0] - pair[1][0] < 12 or abs(pair[0][1] - pair[1][1]) > 2:
                raise RuntimeError(f'Unexpected stereo disparity for target {index + 1}: {pair}')
            if not records:
                # Each viewport is 320x360. The first target is directly ahead and slightly below eye level.
                if any(abs(x - 160) > 10 or not 183 < y < 203 for x, y in pair):
                    raise RuntimeError(f'Unexpected first target position: {pair}')
            else:
                for current, origin in zip(pair, records[0]):
                    horizontal = (current[0] - origin[0]) * np.sign(point[0])
                    vertical = (current[1] - origin[1]) * np.sign(WINDOWS_FIVE_TARGETS[0][1] - point[1])
                    if min(horizontal, vertical) < 5:
                        raise RuntimeError(f'Target {index + 1} appeared in the wrong quadrant: {pair}')
            records.append(pair)
            presenter.clear()
            wait_for(lambda: dots(background) == [None, None], 'hidden target over the live primary scene')
        label = verify_fit_label(presenter, framebuffer, wait_for)
    wait_for(lambda: 'SRanipal Linux calibration overlay' not in client_states(), 'overlay client teardown')
    if primary_state() != before:
        raise RuntimeError('HelloXR lost its original primary session')
    return {'overlay_z': overlay['z'], 'stereo_ipd_m': reading.value, 'viewport_px_per_eye': [320, 360],
            'target_centroids_per_eye_px': records, 'all_targets_hidden_after_clear': True,
            'fit_label_orientation': label, 'focused_primary_survived': True}


def verify_profile_restarts(root, read, profile, tracker):
    from sranipal_linux.tobii_commands import calibration_apply

    runs = []
    for mode, device_id, expected_ops, outcome in (
            ('different-id', 12, [1200, 1110, 1220, 1230], 'applied'),
            ('same-id', 45, [1200, 1220, 1230], 'unchanged')):
        child = root / ('restart-' + mode)
        child.mkdir()
        hold = child / 'hold'
        with tracker.native_tracker(child, 'restart-' + mode, ready_file='hold'):
            # The same SDK client stays initialized while the peer holds the
            # restore or subscription acknowledgement after catalogue discovery.
            before = tracker.captured(child)
            if [r.opcode for r in before] != expected_ops[:2]:
                raise RuntimeError(f'Unexpected startup request with device ID {device_id}')
            if mode == 'different-id' and before[1].payload != calibration_apply(1, profile.blob, backend='python').payload:
                raise RuntimeError('Startup upload does not contain the exact newly calibrated bytes')
            if read() is not None or (root / 'frames/eye.frame').exists():
                raise RuntimeError('Fresh producer exposed gaze before its startup reply')
            hold.unlink()
            sample = tracker.wait_for(read).data
            eyes = (sample.verbose.left, sample.verbose.right)
            expected_x = .125 if sample.frame_sequence % 2 else -.125
            if any(eye.validity & 3 != 3 or eye.direction.x != expected_x for eye in eyes):
                raise RuntimeError('First public Eye v2 gaze lacked a measured binocular ray')
            if [r.opcode for r in tracker.captured(child)] != expected_ops[:-1]:
                raise RuntimeError('Gaze arrived without the complete expected startup USB exchange')
        operations = [r.opcode for r in tracker.captured(child)]
        device = json.loads((child / 'device-result.json').read_text())
        if (device['unit_serial'] != profile.device_identity or device['generations'] != 1 or
                operations != expected_ops or device['calibration_outcome'] != outcome or
                device['stage'] != 'closed' or not device['shutdown_acknowledged'] or
                device['calibration_write_unconfirmed'] or device['calibration_session_unresolved']):
            raise RuntimeError(f'Unexpected restart result for device profile {device_id}: {operations}, {device}')
        if read() is not None:
            raise RuntimeError('Retired producer left a public gaze frame behind')
        runs.append({'unit_serial': device['unit_serial'], 'initial_device_profile_id': device_id,
                     'calibration_outcome': device['calibration_outcome'],
                     'post_state_usb_opcodes': operations, 'upload_count': operations.count(1110),
                     'public_status_while_reply_held': 13, 'first_public_sequence': sample.frame_sequence,
                     'first_public_validity_left_right': [eye.validity for eye in eyes],
                     'first_public_gaze_x_left_right': [eye.direction.x for eye in eyes],
                     'shutdown_acknowledged': device['shutdown_acknowledged']})
    return {'saved_profile_sha256': hashlib.sha256(profile.blob).hexdigest(),
            'saved_profile_bytes': len(profile.blob), 'public_client_continuously_initialized': True, 'runs': runs}


def verify_sdk():
    with contextlib.ExitStack() as stack:
        return verify_sdk_session(stack)


def verify_sdk_session(stack):
    from unittest.mock import patch

    import test_standalone_usb_calibration as tracker
    from test_standalone_launch_calibration import launch
    from test_standalone_sdk_clients import SDK
    from enrolled_sdk import ENROLLED_CONFIG
    from sranipal_linux.fixation_sdk import sdk_reader
    from sranipal_linux.calibration_client import CalibrationClient
    from sranipal_linux.calibration_results import CalibrationArchive
    from sranipal_linux.tobii_commands import calibration_point, calibration_point_from_htc

    root = Path('/tmp/tracker')
    primary = primary_state()
    env = {'XDG_RUNTIME_DIR': os.environ['XDG_RUNTIME_DIR'], 'PATH': os.environ['PATH']}
    presenter_on_path = shutil.which('sranipal-linux-calibrate-vr', path=env['PATH'])
    # Cargo built the fixture before isolation. The normal native tracker lifecycle
    # and USB I/O still run inside the namespace alongside the production launcher.
    joined = 0
    stack.enter_context(patch.object(tracker, 'fixture_binary', return_value=Path('/usb-fixture')))
    with tracker.native_tracker(root, 'presenter-success'):
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(launch, root, presenter_env=env, timeout=70)
            while not pending.done():
                states = client_states()
                if states.get('HelloXR') != primary:
                    raise RuntimeError('The primary session changed during SDK calibration')
                overlay = states.get('SRanipal Linux calibration overlay')
                if overlay and overlay['act'] and overlay['disp'] and overlay['ovly']:
                    if joined == 0 and not Path(f'/proc/{overlay["pid"]}/exe').samefile(HELPER):
                        raise RuntimeError('SDK selected an overlay outside the verification build')
                    joined += 1
                time.sleep(.3)
            code, log = pending.result()
        if code != 0 or joined == 0 or '63.00 mm (OpenXR stereo views)' not in log:
            raise RuntimeError(f'SDK calibration failed ({code}, {joined} concurrent samples): {log}')
        owner = CalibrationClient(directory=root / 'frames')
        owner.release(owner.initial())
        stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(root / 'frames'),
                                      SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG)))
        read = stack.enter_context(sdk_reader(SDK))
        if read() is None:
            raise RuntimeError('Public Eye v2 client could not read the calibrated producer')
    writes = tracker.captured(root)
    operations = [write.opcode for write in writes]
    if operations != [1470, 1010, 1060] + [1031] * 5 + [1070, 1020, 1100, 1230]:
        raise RuntimeError(f'Unexpected device calibration operations: {operations}')
    for command, point in zip(writes[3:8], WINDOWS_FIVE_TARGETS, strict=True):
        coordinates = calibration_point_from_htc(point, backend='python')
        if command.payload != calibration_point(1, coordinates, backend='python').payload:
            raise RuntimeError(f'Unexpected USB target payload for {point}')
    device = json.loads((root / 'device-result.json').read_text())
    closed = device['stage'] == 'closed' and device['generations'] == 1 and device['shutdown_acknowledged']
    if not closed or device['calibration_session_unresolved']:
        raise RuntimeError(f'Unexpected native device teardown: {device}')
    history = (root / 'state/sranipal-linux/calibration-history.ini').read_text()
    archive_path = root / 'profiles' / (hashlib.sha256(b'unit').hexdigest() + '.json')
    profile = CalibrationArchive.load(archive_path, device_identity='unit')
    if 'EverCalibrated=1' not in history or (profile.profile_id, profile.blob) != (45, b'native tracker calibration'):
        raise RuntimeError('Saved calibration profile or history did not match')
    restart = verify_profile_restarts(root, read, profile, tracker)
    if CalibrationArchive.load(archive_path, device_identity='unit') != profile:
        raise RuntimeError('Restart changed the persisted calibration archive')
    wait_for(lambda: 'SRanipal Linux calibration overlay' not in client_states(), 'SDK overlay teardown')
    if primary_state() != primary:
        raise RuntimeError('The original primary session was lost at SDK teardown')
    return {'sdk_status': code, 'backend_selection': 'automatic',
            'presenter_discovery': 'PATH' if presenter_on_path else 'SDK checkout-relative',
            'overlay_helper_discovery': 'automatic, executable matched private build',
            'sdk_source_sha256': hashlib.sha256(Path('/project/native/sranipal_linux.c').read_bytes()).hexdigest(),
            'concurrent_primary_and_overlay_observations': joined,
            'usb_opcodes': operations, 'matched_collect_payloads': 5,
            'usb_request_sha256': hashlib.sha256(b''.join(w.encode(backend='python') for w in writes)).hexdigest(),
            'calibration_handle_reacquired': True, 'history_saved': True, 'saved_profile_id': profile.profile_id,
            'fresh_producer_restarts': restart,
            'producer_generations': device['generations'], 'frames_published': device['frames_published'],
            'shutdown_acknowledged': True, 'calibration_session_unresolved': False, 'focused_primary_survived': True}


def main():
    # Only the wrapper constructs this private directory layout.
    if not (Path('/project').is_dir() and Path('/hello_xr').is_file() and os.getenv('XDG_RUNTIME_DIR') == '/tmp/user'):
        raise RuntimeError('Use tools/verify_monado_overlay.sh')
    Path('/tmp/user').chmod(0o700)
    Path('/tmp/fb').mkdir()
    sdk = Path('/usb-fixture').is_file()
    targets = ['sranipal-linux-openxr-overlay']
    if sdk:
        targets.append('SRanipal')
    subprocess.run(['cmake', '-S', '/project', '-B', BUILD], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(['cmake', '--build', BUILD, '--target', *targets], check=True,
                   stdout=subprocess.DEVNULL)
    with contextlib.ExitStack() as stack:
        stack.enter_context(service(['Xvfb', ':89', '-screen', '0', '640x360x24', '-fbdir', '/tmp/fb',
                                     '-nocursor', '-nolisten', 'tcp']))
        wait_for(lambda: Path('/tmp/.X11-unix/X89').is_socket(), 'isolated X server')
        stack.enter_context(service(['monado-service']))
        wait_for(lambda: Path('/tmp/user/monado_comp_ipc').is_socket(), 'private Monado service')
        stack.enter_context(service(['/hello_xr', '-g', 'Vulkan2']))
        presentation = verify_pixels()
        service_log = Path('/tmp/monado-service.log').read_text()
        version = re.search(r"Monado\(XRT\).*? '([^']+)' starting up", service_log)
        report = {'scope': 'Private Monado compositor, Khronos HelloXR foreground application and production calibration overlay',
                  'device': 'Simulated HMD', 'monado_version': version.group(1) if version else None,
                  'vulkan_icd': Path(os.environ['VK_DRIVER_FILES']).name,
                  'focused_primary': 'HelloXR', 'hardware_tested': False, 'physical_gaze_accuracy_measured': False,
                  'overlay_source_sha256': hashlib.sha256(Path('/project/native/openxr_overlay.c').read_bytes()).hexdigest(),
                  'presentation': presentation}
        if sdk:
            report['sdk_calibration'] = verify_sdk()
        print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
