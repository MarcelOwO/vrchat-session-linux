"""Initialize a real VRCFaceTracking facial client before the first authenticated raw frame."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.facial_input import FacialInputServer
from sranipal_linux.facial_readiness import announce_facial_camera
from sranipal_linux.frames import LipWire, publish
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.rust_library import default_library
from test_hosted_facial_host import image_sample, raw_sample
from test_rust_facial_vrcft import APPLICATION, MODULE, TRIAL
from test_standalone_sdk_clients import SDK


class FacialClient(TRIAL.ModuleLipTrial):
    def __init__(self, module):
        super().__init__(module, APPLICATION)
        self.observed = []

    def match_update(self, body):
        self.observed.append(self.read_update(body)[0])

    def wait_for(self, condition, message, timeout=5.):
        deadline = time.monotonic() + timeout
        while not condition():
            self.poll()
            if time.monotonic() >= deadline:
                raise TimeoutError(message)
            time.sleep(.002)


def verify_cold_facial(module=None, *, backend='python'):
    check = unittest.TestCase()
    sdk = Path(os.environ.get('SRANIPAL_TEST_LIBRARY', SDK)) if module is None else module.with_name('libSRanipal.so')
    module = MODULE if module is None else module
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        producer, client, package = (root / name for name in ('producer', 'client', 'module'))
        for directory in (producer, client, package):
            directory.mkdir(mode=0o700)
        shutil.copy2(module, package / module.name)
        shutil.copy2(sdk, package / 'libSRanipal.so')
        stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(producer)))
        server = FacialInputServer('cold camera', directory=producer).start()
        stack.callback(server.close)
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), announce=True,
                           external_face=True, external_face_input=True, registry_backend=backend,
                           callback_backend=backend, output_backend=backend, control_backend=backend,
                           transport_backend=backend)
        host.start(0, 0)
        stack.callback(host.close)
        ready = stack.enter_context(announce_facial_camera(producer, 'both'))
        deadline = time.monotonic() + 5
        while not host.facial_input_status()['connected']:
            if time.monotonic() >= deadline:
                raise TimeoutError('External raw input handshake')
            time.sleep(.003)
        os.link(producer / 'eye.ports', client / 'eye.ports')
        trial = FacialClient(package / module.name)
        stack.callback(trial.close)
        trial.start(str(client))
        child = trial.child
        trial.wait_for(lambda: trial.updates >= 3, 'Cold lip initialization')
        missing = (float(2**32),) * len(trial.shapes)
        check.assertTrue(trial.initialized)
        check.assertTrue(all(values == missing for values in trial.observed))
        check.assertFalse((producer / 'lip.frame').exists())

        # A fresh-looking file left by another writer in the module's directory
        # must never become this registered camera's data.
        trap = LipWire(frame=999, time=999)
        trap.weights[:] = [.375] * 60
        poison = trial.sdk_values(trap)
        publish(trap, directory=client)
        previous = trial.updates
        trial.wait_for(lambda: trial.updates >= previous + 4, 'Receiving pending-camera updates')
        check.assertFalse(poison in trial.observed, 'VRCFT used the client-local file before the first raw output')
        check.assertTrue(all(values == missing for values in trial.observed))

        reference = LipPostprocessor()
        expected_vectors = set()
        for index in range(1, 41):
            raw = raw_sample(index)
            reference_output = LipWire()
            reference_output.weights[:] = reference.step(raw)
            expected = trial.sdk_values(reference_output)
            expected_vectors.add(expected)
            stamp = time.monotonic_ns()
            server.publish(image_sample(index), raw, timestamp_ms=index*16, published_ns=stamp, generation=0)
            trial.wait_for(lambda: host._facial_last_input_ns == stamp, 'Raw input receipt')
            if index == 1:
                ready.close()
            previous = len(trial.observed)
            trial.wait_for(lambda: expected in trial.observed[previous:], f'Unified lip values for raw input {index}')
        check.assertGreater(len(expected_vectors), 2)
        server.close()
        trial.wait_for(lambda: not host.facial_input_status()['connected'], 'Producer disconnect')
        publish(trap, directory=client)
        previous = len(trial.observed)
        trial.wait_for(lambda: missing in trial.observed[previous:], 'Unavailable shapes after producer loss')
        check.assertFalse(poison in trial.observed, 'VRCFT substituted client-local weights for raw output')
        check.assertIsNone(child.poll())
        check.assertIs(child, trial.child)
        check.assertFalse((producer / 'lip.frame').exists())
        trial.close()
        check.assertTrue(trial.teardown)
        check.assertIsNone(trial.error)
        return dict(scope='Isolated VRCFaceTracking.ModuleProcess and injected raw facial model outputs.',
                    host_backends={name: getattr(host, name + '_backend') for name in
                                   ('registry', 'callback', 'output', 'control', 'transport')},
                    hardware_tested=False, initialized_before_first_sample=True, same_module_process=True,
                    sdk_file_published_by_producer=False, consumer_only_weights_rejected=True,
                    producer_disconnect_invalidated_shapes=True,
                    authenticated_raw_vectors=40, distinct_unified_vectors=len(expected_vectors),
                    matched_shapes=len(trial.shapes), teardown_acknowledged=True,
                    sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in (module, package/'libSRanipal.so', trial.executable)})


@unittest.skipUnless(all(p.is_file() for p in (MODULE, SDK, APPLICATION/'VRCFaceTracking.ModuleProcess')),
                     'Build the native SDK and VRCFT module and install VRCFaceTracking')
class ColdFacialModuleTests(unittest.TestCase):
    def test_registered_module_receives_only_raw_producer_data(self):
        verify_cold_facial()

    @unittest.skipUnless(default_library().is_file(), 'Build the Rust SDK host backends')
    def test_rust_host_registered_module_receives_only_raw_producer_data(self):
        verify_cold_facial(backend='rust')


if __name__ == '__main__':
    if '--report' in sys.argv[1:]:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--report', action='store_true')
        parser.add_argument('--module', type=Path, help='Use this managed module and its packaged native SDK')
        module = parser.parse_args().module
        print(json.dumps({backend: verify_cold_facial(module, backend=backend) for backend in ('python', 'rust')}, indent=2))
    else:
        unittest.main()
