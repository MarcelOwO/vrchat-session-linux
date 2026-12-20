"""Start the combined desktop host before eye discovery and retain its VRCFT client."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from sranipal_linux import eye_service_cli
from sranipal_linux.eye_discovery import EyeUsbCandidate
from sranipal_linux.eye_service import EyeServiceState
from sranipal_linux.facial_input import FacialInputServer
from sranipal_linux.facial_readiness import announce_facial_camera
from sranipal_linux.frames import LipWire
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.rust_library import default_library
from enrolled_sdk import ENROLLED_CONFIG
from test_eye_service_cli import Link, Service, Session, Transport
from test_hosted_facial_host import image_sample, raw_sample
from test_vrcft_hosted_pair import APPLICATION, MODULE, JointClient, Sensor, TRIAL, isolated_module


def verify(module=MODULE, *, backend='python'):
    check = unittest.TestCase()
    missing_eye = (float(2**32),) * 8
    missing_lip = (float(2**32),) * len(TRIAL.ModuleLipTrial.shapes)
    with ExitStack() as stack:
        producer, client, module = isolated_module(stack, module)
        stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG)))
        server = FacialInputServer('same facial camera', directory=producer).start()
        stack.callback(server.close)
        ready = stack.enter_context(announce_facial_camera(producer, 'both'))
        trial = JointClient(module)
        stack.callback(trial.close)
        reference = LipPostprocessor()
        def feed_mouth(index):
            raw = raw_sample(index)
            wire = LipWire()
            wire.weights[:] = reference.step(raw)
            server.publish(image_sample(index), raw, timestamp_ms=index*16, published_ns=time.monotonic_ns(), generation=0)
            return TRIAL.ModuleLipTrial.sdk_values(wire)

        real_start = RuntimeHost.start
        hosts = []
        def start_host(host, *ports):
            result = real_start(host, *ports)
            hosts.append(host)
            return result
        args = ['--device', 'auto', '--channel', 'auto', '--info-method', 'query', '--response-profile',
                'platform-service', '--clock-method', 'ctrl1', '--association', 'wearable-only',
                '--reconnect-after-streaming', '--reconnect-interval', '.01', '--runtime-ports', '0', '0',
                '--sync-interval', '5', '--device-wait', '.05', '--serve-before-eye']
        if backend == 'rust':
            for name in ('registry', 'outputs', 'control', 'transport', 'callbacks'):
                args.extend(['--runtime-' + name, 'rust'])
        def linked(host, camera, predictor):
            with host._lock:
                registry = host._module_registry
                c, p = (registry.modules.get(kind) for kind in (camera, predictor))
                return (registry.states.get(c), registry.states.get(p)) == (2, 2) and (c, p) in registry.links

        child = None
        endpoints = None
        mouth_only = set()
        joint = set()
        scans = 0
        def discover():
            nonlocal scans
            scans += 1
            return [] if scans == 1 else [EyeUsbCandidate('1-2.3', '/dev/fake-eye', '1-2.3')]

        def wait_without_eyes(_delay):
            nonlocal child, endpoints
            check.assertEqual(len(hosts), 1, 'Expected one published host during eye discovery')
            host = hosts[0]
            check.assertIsNone(host.service)
            port_file = producer / 'eye.ports'
            endpoints = port_file.read_bytes()
            os.link(port_file, client / port_file.name)
            check.assertFalse(host._module_available(11), 'Absent eye camera advertised as ready')
            deadline = time.monotonic() + 5
            while not host.facial_input_status()['connected']:
                if time.monotonic() >= deadline:
                    raise TimeoutError('External facial camera handshake')
                time.sleep(.005)
            # The module runs with the default startup policy.
            trial.start(str(client))
            child = trial.child
            trial.wait(lambda: trial.updates >= 3, 'Cold request for both tracking channels')
            check.assertTrue(all(pair == (missing_eye, missing_lip) for pair in trial.received))
            # Waiting mode claims both channels before Initial has completed.
            trial.wait(lambda: linked(host, 9, 15),
                       'Facial predictor initialization before eye discovery')
            for index in range(1, 41):
                start = trial.updates
                mouth = feed_mouth(index)
                trial.wait(lambda: (missing_eye, mouth) in trial.received[start:], f'Mouth frame {index} while eyes are absent')
                mouth_only.add(mouth)
                ready.close()
            check.assertGreater(len(mouth_only), 2)
            check.assertTrue(all(eye == missing_eye for eye, _ in trial.received))

        def measure_joint(sensor):
            host = hosts[0]
            check.assertIs(host.service.runtime, sensor)
            port_file = producer / 'eye.ports'
            check.assertEqual(port_file.read_bytes(), endpoints)
            check.assertEqual((client / port_file.name).read_bytes(), endpoints)
            # Keep publishing both sources while the module's background eye
            # retry runs. A wearable camera has no image predictor module.
            deadline = time.monotonic() + 8
            index = 40
            while len(joint) < 12 and time.monotonic() < deadline:
                index += 1
                start = trial.updates
                eye = TRIAL.ModuleEyeTrial.sdk_values(sensor.feed(index))
                mouth = feed_mouth(index)
                next_frame = time.monotonic() + .03
                while time.monotonic() < next_frame:
                    trial.poll()
                    if (eye, mouth) in trial.received[start:]:
                        joint.add((eye, mouth))
                        break
                    time.sleep(.002)
            check.assertEqual(len(joint), 12)
            check.assertGreater(len({eye for eye, _ in joint}), 2)
            check.assertGreater(len({mouth for _, mouth in joint}), 2)
            check.assertIs(trial.child, child)
            check.assertIsNone(child.poll())
            check.assertTrue(trial.initialized)
            check.assertFalse(any(client.glob('*.frame')))
            check.assertFalse(any(producer.glob('*.frame')))
            trial.close()
            check.assertTrue(trial.teardown)
            check.assertIsNone(trial.error)
        finished = False
        class EyeService(Service):
            def __init__(self, session, **options):
                super().__init__(session, **options)
                self.runtime = Sensor('wearable-only')
                session.unit_info = {'serial': 'synthetic eye'}
            def step(self, deadline):
                nonlocal finished
                if self.state == EyeServiceState.STREAMING:
                    measure_joint(self.runtime)
                    finished = True
                super().step(deadline)
            def enable_calibration_api(self, **_):
                pass
        options = eye_service_cli.parser().parse_args(args)
        options._stop_requested = lambda: finished
        with patch.object(RuntimeHost, 'start', start_host), patch(
                'sranipal_linux.eye_discovery.discover_eye_usb', side_effect=discover):
            status = eye_service_cli.run(options, transport_factory=Transport, link_factory=Link,
                                         session_factory=Session, service_factory=EyeService, sleep=wait_without_eyes)
        check.assertEqual((status, scans, len(hosts)), (0, 2, 1))
        return dict(hardware_tested=False, host_backend=backend, wait_for_producer=True,
                    empty_usb_scans=1, claimed_channels=['eye', 'mouth'], facial_fields_per_pose=len(missing_lip),
                    unavailable_eye_fields_before_discovery=8, distinct_mouth_poses_before_eye=len(mouth_only),
                    simultaneous_eye_and_mouth_vectors=len(joint), same_child_and_ports=True,
                    producer_and_consumer_frame_files=0, teardown_acknowledged=True,
                    sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in (module, module.with_name('libSRanipal.so'), trial.executable)})


@unittest.skipUnless(MODULE.is_file() and (APPLICATION/'VRCFaceTracking.ModuleProcess').is_file(),
                     'Build the current bridge and install the VRCFaceTracking application')
class BeforeEyeTests(unittest.TestCase):
    def test_face_first_through_combined_host(self):
        verify()

    @unittest.skipUnless(default_library().is_file(), 'Build the Rust SDK host backends')
    def test_face_first_through_rust_host(self):
        verify(backend='rust')


if __name__ == '__main__':
    if '--report' in sys.argv:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--report', action='store_true')
        parser.add_argument('--module', type=Path, default=MODULE)
        module = parser.parse_args().module
        print(json.dumps(dict(date_utc=datetime.now(timezone.utc).date().isoformat(),
                              scope='VRCFT ModuleProcess and packaged SDK, injected USB discovery, gaze and facial inputs.',
                              reproduce='PYTHONPATH=src .venv/bin/python tests/test_vrcft_before_eye.py --report',
                              backends={backend: verify(module, backend=backend) for backend in ('python', 'rust')}), indent=2))
    else:
        unittest.main()
