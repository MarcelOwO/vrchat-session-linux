"""Verify Python-published eye and facial data with an isolated VRCFaceTracking module process."""
import argparse
from contextlib import ExitStack
import hashlib
import io
import json
import math
import os
from pathlib import Path
import struct
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from sranipal_linux.frames import EyeDataV2, LipWire, publish
from sranipal_linux.lip_shapes import LipShapeV2
from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.runtime_host import RuntimeHost
from vrcft_eye_trial import CombinedModuleTrial, ModuleEyeTrial, ModuleLipTrial


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODULE = ROOT / 'build/vrcft-linux/SRanipalExtTrackingModule.dll'
FACIAL_PREVIEW = bytes(320_000)
EYE_IMAGES = bytes(20_000)
FRAME_INTERVAL = .03


def publish_pair(directory, sequence):
    level = (sequence % 64) / 64
    timestamp = sequence * 30
    eye = EyeDataV2(frame_sequence=sequence, timestamp=timestamp)
    for side, sample in enumerate((eye.verbose.left, eye.verbose.right)):
        sample.validity = 14  # Direction, pupil diameter and openness.
        sample.direction.x = (.5 - level) if side else (level - .5)
        sample.direction.y = (level - .25) / (4 if side else 2)
        sample.direction.z = math.sqrt(1 - sample.direction.x**2 - sample.direction.y**2)
        sample.openness = 1 - level if side else level
        sample.pupil_diameter_mm = 4.5 + level / (2 if side else 4)
    predictions = [0.] * 30
    predictions[2:4] = (eye.verbose.left.openness, eye.verbose.right.openness)
    auxiliary = (bytes(eye.verbose) + struct.pack('<6f', *predictions[:6]) +
                 EYE_IMAGES + struct.pack('<30f', *predictions))
    face = LipWire(frame=sequence, time=timestamp)
    # Distinct phases and rates distinguish sides, upper/lower funnels and
    # secondary mappings. Non-dyadic inputs exercise managed float rounding.
    for shape in LipShapeV2:
        face.weights[shape] = ((sequence * (int(shape) + 1) + 17 * int(shape)) % 97) / 96
    publish(eye, directory, eye_aux=auxiliary)
    publish(face, directory, preview=FACIAL_PREVIEW)


class ReplayTrial(CombinedModuleTrial):
    def __init__(self, module, application):
        super().__init__(module, application)
        self.eye_vectors = set()
        self.facial_vectors = set()

    def match_update(self, body):
        previous = self.matches
        super().match_update(body)
        if self.matches > previous:
            self.eye_vectors.add(ModuleEyeTrial.read_update(body)[0])
            self.facial_vectors.add(ModuleLipTrial.read_update(body)[0])


def observe_host(host, child, sdk):
    # Btrfs can report different device numbers through maps and stat for the
    # same file. Match the exact resolved path and inode of the supplied SDK.
    expected_inode = str(sdk.stat().st_ino)
    expected_path = str(sdk).replace('\n', r'\012')
    parent_maps = Path('/proc/self/maps').read_text()
    child_maps = Path(f'/proc/{child.pid}/maps').read_text()
    sdk_loaded = False
    for row in child_maps.splitlines():
        fields = row.split(None, 5)
        if len(fields) == 6 and fields[4] == expected_inode and fields[5] == expected_path:
            sdk_loaded = True
            break
    with host._lock:
        registry = host._module_registry
        modules = sorted(k for k, handle in registry.modules.items() if handle in registry.states)
        links = sorted([registry.kind_for_handle(a), registry.kind_for_handle(b)] for a, b in registry.links)
    return dict(module_kinds=modules, linked_modules=links, host_connections=host.context_count,
                compiled_linux_sdk_mapped_in_moduleprocess=sdk_loaded,
                rust_ffi_mapped_in_host_or_child=('libsranipal_ffi.so' in parent_maps or
                                                 'libsranipal_ffi.so' in child_maps))


def run(module, application):
    trial = ReplayTrial(module, application)
    sdk = trial.module.with_name('libSRanipal.so').resolve(strict=True)
    with ExitStack() as owned:
        directory = Path(owned.enter_context(tempfile.TemporaryDirectory(prefix='srl-python-vrcft-')))
        # Clear tracking-specific overrides so the host exercises the normal Python
        # defaults. ModuleTrial places its child and its SDK in this same directory.
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(SRANIPAL_LINUX_FRAME_DIR=str(directory), SRANIPAL_LINUX_HID_NODE='frame')
        owned.enter_context(patch.dict(os.environ, env, clear=True))
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')),
                           announce=True, external_face=True)
        backends = {k: getattr(host, k) for k in ('tracking_numeric_backend', 'registry_backend',
                    'callback_backend', 'output_backend', 'control_backend', 'transport_backend')}
        if set(backends.values()) != {'python'}:
            raise RuntimeError(f'Expected Python host backends, observed {backends}')
        host.start(0, 0)
        owned.callback(host.close)
        sequence = 0
        snapshot = None
        try:
            trial.start(str(directory))
            start = time.monotonic()
            next_time = start
            while time.monotonic() - start < 15:
                now = time.monotonic()
                if now >= next_time:
                    sequence += 1
                    publish_pair(directory, sequence)
                    for kind in ('eye', 'lip'):
                        frame = read_live_frame(kind, directory=directory)
                        if frame is not None:
                            trial.observe(frame)
                    next_time = now + FRAME_INTERVAL
                trial.poll()
                if (len(trial.eye_vectors) >= 48 and len(trial.facial_vectors) >= 48 and
                        trial.matches >= 150 and now - start >= 2.5):
                    snapshot = observe_host(host, trial.child, sdk)
                    break
                time.sleep(.001)
        finally:
            trial.close()
        deadline = time.monotonic() + 2
        while host.context_count and time.monotonic() < deadline:
            time.sleep(.005)
        shape_ranges = {name: (min(column), max(column))
                        for (name, _), column in zip(ModuleLipTrial.shapes, zip(*trial.facial_vectors))}
        varying_shapes = [name for name, (low, high) in shape_ranges.items() if high > low]
        negative_upper_raiser = shape_ranges.get('MouthRaiserUpper', (0., 0.))[0] < 0
        jaw_exceeded_one = shape_ranges.get('JawOpen', (0., 0.))[1] > 1
        report = {**trial.report(), 'distinct_matching_binocular_eye_vectors': len(trial.eye_vectors),
                  'distinct_matching_facial_vectors': len(trial.facial_vectors), 'published_eye_lip_pairs': sequence,
                  'varying_facial_shapes': varying_shapes, 'negative_upper_raiser_observed': negative_upper_raiser,
                  'jaw_above_one_observed': jaw_exceeded_one,
                  'observed_host': snapshot, 'backends': backends, 'post_teardown_host_connections': host.context_count}
        report['passed'] = bool(report['passed'] and len(varying_shapes) == len(ModuleLipTrial.shapes)
                                and negative_upper_raiser and jaw_exceeded_one
                                and snapshot and snapshot['host_connections'] == 1
                                and [9, 15] in snapshot['linked_modules'] and [11, 14] in snapshot['linked_modules']
                                and snapshot['compiled_linux_sdk_mapped_in_moduleprocess']
                                and not snapshot['rust_ffi_mapped_in_host_or_child']
                                and report['post_teardown_host_connections'] == 0)
    artifacts = {'module_process': trial.executable, 'module': trial.module, 'compiled_linux_sdk': sdk,
                 'verifier': Path(__file__), 'matcher': ROOT / 'tools/vrcft_eye_trial.py',
                 'host': ROOT / 'src/sranipal_linux/runtime_host.py'}
    return {'scope': 'Generated SDK frame files, default Python tracking host and a separate VRCFaceTracking module '
                     'process. This replay starts at SDK publication and runs without headset access.',
            'rust_release_library_visible': (ROOT / 'rust/target/release/libsranipal_ffi.so').is_file(),
            'sha256': {k: hashlib.sha256(v.read_bytes()).hexdigest() for k, v in artifacts.items()},
            'result': report}


def run_package(package, application):
    payload = package.read_bytes()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive, tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        metadata = json.loads(archive.read('module.json'))
        module = root / 'SRanipalExtTrackingModule.dll'
        if metadata['DllFileName'] != module.name:
            raise ValueError(f'Unexpected module DLL in {package}')
        for path in (module, root / 'libSRanipal.so'):
            path.write_bytes(archive.read(path.name))
        report = run(module, application)
    report['sha256']['zip'] = hashlib.sha256(payload).hexdigest()
    report['package_version'] = metadata['Version']
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--module', type=Path, default=DEFAULT_MODULE,
                        help='Linux tracking module DLL (defaults to the project build)')
    source.add_argument('--package', type=Path, help='Extract and test the module and SDK directly from a release ZIP')
    parser.add_argument('--application', type=Path,
                        default=Path(os.environ.get('VRCFT_DIR', Path.home()/'.local/share/Steam/steamapps/common/VRCFaceTracking')),
                        help='VRCFaceTracking installation directory (defaults to VRCFT_DIR or the Steam installation)')
    args = parser.parse_args()
    application = args.application.expanduser()
    evidence = run_package(args.package.expanduser(), application) if args.package else run(args.module.expanduser(), application)
    print(json.dumps(evidence, indent=2))
    raise SystemExit(0 if evidence['result']['passed'] else 1)
