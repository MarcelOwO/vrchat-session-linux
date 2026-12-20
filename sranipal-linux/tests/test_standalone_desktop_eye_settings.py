"""Drive the Rust desktop's settings timer while actual SDK registrations are live."""
from contextlib import ExitStack
import ctypes as C
import itertools
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from sranipal_linux.frames import LipDataV2
from test_runtime_global_modules import WireClient
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, publish_pair, standalone_host


@unittest.skipUnless(SDK.is_file() and DEFAULT_HOST.is_file(), 'Build the Linux SDK and Rust host')
class DesktopEyeSettingsTests(unittest.TestCase):
    def test_startup_hint_appears_once_on_stderr_only_for_disabled_eye_tracking(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / 'settings.ini'
            for value, count in ((None, 1), (3, 0)):
                with self.subTest(value=value):
                    if value is not None:
                        config.write_text(f'[UserConfig]\nEnableEyeTracking={value}\n')
                    env = dict(os.environ, SRANIPAL_LINUX_USER_CONFIG=str(config))
                    with subprocess.Popen([DEFAULT_HOST, '--frame-dir', root], env=env,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                        try:
                            self.assertTrue(select.select([process.stdout], [], [], 3)[0])
                            ports = json.loads(process.stdout.readline())
                            self.assertEqual(set(ports), {'master_port', 'alive_port'})
                            if value is None:
                                time.sleep(2.2)  # A second poll still sees the missing file.
                        finally:
                            process.terminate()
                            output, errors = process.communicate(timeout=3)
                        self.assertEqual(process.returncode, 0, errors)
                        self.assertEqual(output, '')
                        self.assertEqual(errors.count('sranipal-linux-dashboard and select "Use eye tracking"'), count)

    def test_periodic_stop_preserves_owners_and_never_starts_the_modules(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as cleanup:
            root = Path(temporary)
            config = root / 'settings.ini'
            counter = itertools.count(1)

            def write(value):
                staged = root / 'settings.next'
                staged.write_text(f'[UserConfig]\nAcceptEULA=1\nEnableEyeTracking={value}\n')
                staged.replace(config)

            def publish():
                publish_pair(root, next(counter), .75)

            write(1)
            publish()
            _, (master, _) = cleanup.enter_context(standalone_host(root, user_config=config))
            cleanup.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(master),
                SRANIPAL_LINUX_USER_CONFIG=str(config), SRANIPAL_LINUX_FRAME_DIR=str(root),
                SRANIPAL_LINUX_EYE_ENABLED='1', SRANIPAL_LINUX_HID_NODE='frame'))
            sdk = C.CDLL(str(SDK))
            for family in (0, 2, 3):
                publish()
                self.assertEqual(sdk.Initial(family, None), 0)
                cleanup.callback(sdk.Release, family)

            control = WireClient(master, os.getpid() + 100000)
            cleanup.callback(control.close)
            handles = {}
            for kind in (11, 12, 14, 9, 15):
                code, handles[kind] = control.create(kind)
                self.assertEqual(code, 0)

            def states():
                publish()
                values = []
                for handle in handles.values():
                    status, info = control.info(handle)
                    self.assertEqual(status, 0)
                    values.append(struct.unpack_from('<h', info, 4)[0])
                return tuple(values)

            running, stopped = (2, 2, 2, 2, 2), (3, 3, 2, 2, 2)
            self.assertEqual(states(), running)
            write(2)  # Desktop default sentinel acts as disabled.
            deadline = time.monotonic() + 4
            while states() != stopped and time.monotonic() < deadline:
                time.sleep(.04)
            self.assertEqual(states(), stopped)
            self.assertEqual(sdk.GetLipData_v2(C.byref(LipDataV2())), 0)

            # Let an entire settings poll go by after enabling. Only a client
            # Start call may resume the stopped camera and v1 predictor.
            write(3)
            deadline = time.monotonic() + 2.3
            while time.monotonic() < deadline:
                self.assertEqual(states(), stopped)
                time.sleep(.06)
            admin = WireClient(master, 0)
            cleanup.callback(admin.close)
            for kind in (11, 12):
                self.assertEqual(admin.command(12, handles[kind]), 0)
                # The non-owner stop would shut down a module with an empty
                # ownership set. The original SDK client retained its ownership.
                self.assertEqual(control.command(13, handles[kind]), 0)
            self.assertEqual(states(), running)
