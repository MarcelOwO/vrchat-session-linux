"""Check synthetic tracking through the full VRCFaceTracking desktop and OSC."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from sranipal_linux.frames import EyeDataV2, LipWire, publish
from sranipal_linux.lip_shapes import LipShapeV2
from sranipal_linux.runtime_host import RuntimeHost


def osc_fields(packet):
    """Read the three native tracking endpoints, including nested OSC bundles."""
    if packet.startswith(b'#bundle\0'):
        fields = {}
        offset = 16
        while offset < len(packet):
            size, = struct.unpack_from('>I', packet, offset)
            end = offset + 4 + size
            if not size or end > len(packet):
                raise ValueError('Invalid OSC bundle element length')
            fields.update(osc_fields(packet[offset + 4:end]))
            offset = end
        return fields
    address = packet[:packet.index(b'\0')]
    offset = (len(address) + 4) // 4 * 4
    tags = packet[offset:packet.index(b'\0', offset)]
    offset += (len(tags) + 4) // 4 * 4
    if address == b'/tracking/eye/LeftRightPitchYaw' and tags == b',ffff':
        return {'gaze': struct.unpack_from('>4f', packet, offset)}
    if address == b'/tracking/eye/EyesClosedAmount' and tags == b',f':
        return {'closed': struct.unpack_from('>f', packet, offset)}
    if address == b'/tracking/face/v1' and tags == b',b':
        size, = struct.unpack_from('>I', packet, offset)
        if size != 102 or len(packet) < offset + 4 + size:
            raise ValueError('Expected a complete 102-byte native face blob')
        blob = memoryview(packet)[offset + 4:offset + 4 + size]
        # VRChat's zero-based native face key order. Bilateral fields are right then left.
        return {'jaw': tuple(blob[36:38]), 'lip_funnel_upper_then_lower': tuple(blob[50:54]),
                'mouth_stretch_right_left': tuple(blob[76:78])}
    return {}


def verify(package, application, additional_modules):
    package = package.resolve(strict=True)
    application = application.resolve(strict=True)
    executable = (application / 'VRCFaceTracking').resolve(strict=True)
    # Each stage changes both gaze axes, average openness and both jaw fields.
    # Binary fractions avoid ambiguity at the native face blob's byte rounding.
    targets = (
        (.25, -.125, -.375, .125, .75, .5, .25, .125),
        (-.125, .25, .25, -.375, .25, .375, .75, .5),
        (.375, .125, -.25, -.125, .875, .75, .5, .25),
    )
    facial_targets = ((.5, 0., .75, 0.), (0., .75, 0., .5), (.125, .625, .375, .875))
    eye, lip = EyeDataV2(), LipWire()
    for side in (eye.verbose.left, eye.verbose.right):
        side.validity = 14
        side.direction.z = 1.
        side.pupil_diameter_mm = 4.

    with tempfile.TemporaryDirectory(prefix='sranipal-desktop-osc-') as temporary, ExitStack() as resources:
        root = Path(temporary)
        for name in ('home', 'config', 'data', 'run', 'tmp', 'cache', 'state', 'frames'):
            (root / name).mkdir(mode=0o700)
        registry = root / 'config/VRCFaceTracking/CustomLibs'
        with zipfile.ZipFile(package) as archive:
            metadata = json.loads(archive.read('module.json'))
            destination = registry / 'linux-module'
            destination.mkdir(parents=True)
            for name in ('module.json', 'SRanipalExtTrackingModule.dll', 'libSRanipal.so'):
                (destination / name).write_bytes(archive.read(name))
        installed_names = [metadata['ModuleName']]
        for index, source in enumerate(additional_modules):
            shutil.copytree(source, registry / f'additional-module-{index}')
            installed_names.append(json.loads((source / 'module.json').read_text())['ModuleName'])

        output = resources.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        output.bind(('127.0.0.1', 0))
        output.setblocking(False)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as incoming:
            incoming.bind(('127.0.0.1', 0))
            input_port = incoming.getsockname()[1]
        settings = root / 'config/VRCFaceTracking/VRCFaceTracking/ApplicationData/LocalSettings.json'
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({
            'OSCInPort': str(input_port),
            'OSCOutPort': str(output.getsockname()[1]),
            'OSCAddress': json.dumps('127.0.0.1'),
        }))
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith('SRANIPAL_') and key not in (
                           'DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'DBUS_SESSION_BUS_ADDRESS',
                           'SteamAppId', 'STEAM_COMPAT_CLIENT_INSTALL_PATH')}
        environment.update(
            SRANIPAL_LINUX_USER_CONFIG=str(Path(__file__).resolve().parents[1] /
                                           'fixtures/enrolled/sranipal-linux/SRanipalConfig.ini'),
            HOME=str(root / 'home'), XDG_CONFIG_HOME=str(root / 'config'),
            XDG_DATA_HOME=str(root / 'data'), XDG_CACHE_HOME=str(root / 'cache'),
            XDG_STATE_HOME=str(root / 'state'), XDG_RUNTIME_DIR=str(root / 'run'),
            TMPDIR=str(root / 'tmp'), SRANIPAL_LINUX_FRAME_DIR=str(root / 'frames'),
            SRANIPAL_LINUX_HID_NODE='frame', SENTRY_DSN='', LIBGL_ALWAYS_SOFTWARE='1',
        )
        resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(root / 'frames')))
        service = SimpleNamespace(state=SimpleNamespace(value='streaming'),
                                  runtime=SimpleNamespace(association='wearable-only'))
        host = RuntimeHost(service, external_face=True, announce=True)
        resources.callback(host.close)
        host.start(0, 0)
        log = resources.enter_context((root / 'process.log').open('w'))
        child = None
        stage, packets = 0, 0
        observed = {}
        matches = []
        deadline = time.monotonic() + 20
        try:
            while stage < len(targets) and time.monotonic() < deadline:
                lx, ly, rx, ry, left_open, right_open, jaw_open, jaw_right = targets[stage]
                eye.verbose.left.direction.x, eye.verbose.left.direction.y = lx, ly
                eye.verbose.right.direction.x, eye.verbose.right.direction.y = rx, ry
                eye.verbose.left.openness, eye.verbose.right.openness = left_open, right_open
                lip.weights[3], lip.weights[0] = jaw_open, jaw_right
                upper, lower, stretch_right, stretch_left = facial_targets[stage]
                lip.weights[LipShapeV2.MouthUpperOverturn] = upper
                lip.weights[LipShapeV2.MouthLowerOverturn] = lower
                lip.weights[LipShapeV2.MouthSadRight] = stretch_right
                lip.weights[LipShapeV2.MouthSadLeft] = stretch_left
                eye.frame_sequence += 1
                lip.frame += 1
                publish(eye, directory=root / 'frames', eye_aux=bytes(eye.verbose))
                publish(lip, directory=root / 'frames')
                if child is None:
                    child = subprocess.Popen(
                        ['xvfb-run', '-a', '-s', '-screen 0 1024x768x24 -nolisten tcp', str(executable)],
                        cwd=application, env=environment, stdin=subprocess.DEVNULL,
                        stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                    )
                if child.poll() is not None:
                    break
                for _ in range(64):
                    try:
                        packet, _ = output.recvfrom(65535)
                    except BlockingIOError:
                        break
                    packets += 1
                    observed.update(osc_fields(packet))
                    expected = {
                        'gaze': tuple(-math.degrees(math.atan(value)) for value in (ly, lx, ry, rx)),
                        'closed': (1 - (left_open + right_open) / 2,),
                        'jaw': (int(jaw_open * 255), int(jaw_right * 255)),
                        'lip_funnel_upper_then_lower': tuple(int(v * 255) for v in (upper, upper, lower, lower)),
                        'mouth_stretch_right_left': (int(stretch_right * 255), int(stretch_left * 255)),
                    }
                    # The desktop can send changed endpoints in separate packets.
                    # Only observations received during this stage are considered.
                    if all(key in observed and len(observed[key]) == len(values)
                           and all(abs(a - b) < 1e-4 for a, b in zip(observed[key], values))
                           for key, values in expected.items()):
                        matches.append(dict(observed))
                        stage += 1
                        observed.clear()
                        break
                time.sleep(.008)
            contexts = host.context_count
        finally:
            if child is not None:
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=3)
        log.flush()
        log_text = (root / 'process.log').read_text(errors='replace')
        initialized = 'Eye: True Expr: True' in log_text
        report = {
            'mode': 'synthetic-desktop-osc',
            'module_version': metadata['Version'],
            'package_sha256': hashlib.sha256(package.read_bytes()).hexdigest(),
            'application_sha256': hashlib.sha256(executable.read_bytes()).hexdigest(),
            'installed_modules': installed_names,
            'eye_and_expression_initialized': initialized,
            'registered_runtime_contexts': contexts,
            'osc_datagrams': packets,
            'matched_stages': matches,
            'expected_stage_count': len(targets),
            'passed': initialized and contexts > 0 and stage == len(targets),
            'scope': 'Full desktop in a temporary host profile under Xvfb. Synthetic frames pass through a registered runtime, the module process and native OSC. Steam-container loading, hardware accuracy and in-game avatar motion require separate checks.',
        }
        if not report['passed']:
            report['last_observed'] = observed
            report['desktop_log_tail'] = log_text[-4000:]
        return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('package', type=Path)
    parser.add_argument('application', type=Path)
    parser.add_argument('--additional-module', type=Path, action='append', default=[],
                        help='Copy another installed module directory into the temporary profile')
    args = parser.parse_args()
    result = verify(args.package, args.application, args.additional_module)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result['passed'] else 1)
