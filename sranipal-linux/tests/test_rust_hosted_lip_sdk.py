"""Read standalone Rust replay through registered ViveSR facial modules."""
import ctypes as C
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from sranipal_linux.frames import LipDataV1, LipDataV2
from sranipal_linux.runtime_host import RuntimeHost
from test_hosted_facial_host import HostFixture
from test_rust_facial_runtime import EXE, command, environment, expression_patterns, write_replay


@unittest.skipUnless(EXE.is_file() and os.getenv('SRANIPAL_TEST_LIBRARY'),
                     'Requires release facial producer and Linux SDK')
class RustHostedFacialSdkTests(HostFixture):
    def test_registered_getters_receive_images_and_resume_after_producer_restart(self):
        root = Path(self.directory)
        path = root / 'recording'
        first, second = expression_patterns()
        images = [first] * 48 + [second] * 20
        write_replay(path, images)
        eye = SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=SimpleNamespace())
        self.start_host(RuntimeHost(eye, external_face=True, external_face_input=True))
        self.resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(self.master)))
        sdk = C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        sdk.SRanipalLinux_DestroyRuntimeConnection()
        self.resources.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)
        sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
        getters = {1: (sdk.GetLipData, LipDataV1), 3: (sdk.GetLipData_v2, LipDataV2)}
        for read, record in getters.values():
            read.argtypes = [C.POINTER(record)]
        epochs = []
        for generation in range(2):
            # Frame files omit all preview bytes. A correct image can only
            # arrive through the raw stream and a registered camera module.
            args = command(path, root, '--hosted-input', '--no-preview', '--replay-fps', '35')
            with subprocess.Popen(args, env=environment(root), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as producer:
                try:
                    self.wait_for(lambda: self.host._facial_last_input_ns is not None,
                                  'Host received no Rust input', timeout=5)
                    if generation == 0:
                        for kind in getters:
                            self.assertEqual(sdk.Initial(kind, None), 0)
                            self.resources.callback(sdk.Release, kind)
                    epochs.append(self.host._facial_input_epoch)
                    samples = {1: [], 3: []}
                    until = time.monotonic() + 6
                    while producer.poll() is None and time.monotonic() < until:
                        for kind, (read, record) in getters.items():
                            image = (C.c_ubyte * 320000)()
                            result = record()
                            result.image = C.addressof(image)
                            if read(C.byref(result)) == 0:
                                index, remainder = divmod(result.time - 100, 17)
                                self.assertEqual(remainder, 0)
                                self.assertIn(index, range(len(images)))
                                self.assertEqual(bytes(image), images[index].tobytes())
                                if not samples[kind] or samples[kind][-1][0] != result.frame:
                                    samples[kind].append((result.frame, list(result.weights)))
                        time.sleep(.004)
                    stdout, stderr = producer.communicate(timeout=3)
                finally:
                    if producer.poll() is None:
                        producer.terminate()
                        producer.communicate(timeout=3)
            self.assertEqual(producer.returncode, 0, stderr)
            report = json.loads(stdout)
            server = report['hosted_input']['server']
            self.assertGreater(server['sent'], 25)
            self.assertEqual(report['hosted_input']['hook_errors'], 0)
            for kind, frames in samples.items():
                self.assertGreater(len(frames), 10, kind)
                self.assertGreater(np.ptp([weights for _, weights in frames], axis=0).max(), 0.02, kind)
            self.wait_for(lambda: self.host._facial_last_input_ns is None, 'Disconnect was not detected')
            for read, record in getters.values():
                self.assertEqual(read(C.byref(record())), 13)
        self.assertNotEqual(epochs[0][0], epochs[1][0])
