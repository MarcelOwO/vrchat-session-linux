"""Legacy SDK initialization through the actual dashboard executable and OpenVR ABI."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from sranipal_linux.dashboard_settings import EyeSettings, EyeSettingsState
from sranipal_linux.frames import EyeDataV2, publish


SDK_CLIENT = """
import ctypes as C, json, os, sys
from sranipal_linux.frames import EyeData, EyeDataV2
sdk = C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
selector = int(sys.argv[1])
result = {'initial': sdk.Initial(selector, None)}
if result['initial'] == 0:
    frame = EyeData() if selector == 0 else EyeDataV2()
    get_eye = sdk.GetEyeData if selector == 0 else sdk.GetEyeData_v2
    state = C.c_int32()
    result['get_status'] = sdk.GetStatus(0, C.byref(state))
    result['status'] = state.value
    result['get_data'] = get_eye(C.byref(frame))
    result['sequence'] = frame.frame_sequence
    result['release'] = sdk.Release(selector)
print(json.dumps(result))
"""
READY = dict(initial=0, get_status=0, status=2, get_data=0, sequence=77, release=0)
CONSENT, LATER, CALIBRATE = '155 250', '110 360', '475 360'


@unittest.skipUnless(os.getenv('SRANIPAL_TEST_LIBRARY'), 'Build the native SDK')
class NativeEyeAgreementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = shutil.which('cc')
        if not cc or not Path('/usr/include/openvr/openvr_capi.h').exists():
            raise unittest.SkipTest('Install the OpenVR C header and C compiler')
        repo = Path(__file__).resolve().parents[1]
        path = os.pathsep.join((str(Path(sys.executable).parent), str(repo/'.venv/bin'), os.defpath))
        entry = shutil.which('sranipal-linux-dashboard', path=path)
        if not entry:
            raise unittest.SkipTest('Install the project dashboard console entry point')
        cls.cli_dir = str(Path(entry).parent)
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.driver = Path(cls.build.name) / 'libtestopenvr.so'
        subprocess.run([cc, '-shared', '-fPIC', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                        str(Path(__file__).with_name('native_agreement_openvr.c')), '-o', str(cls.driver)],
                       check=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / 'events.log'
        self.log.touch()
        self.clicks = self.root / 'clicks.txt'
        self.settings = EyeSettings(self.root / 'profile.ini')
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(('SRANIPAL_LINUX_', 'AGREEMENT_TEST_'))}
        self.env.update(HOME=tmp.name, XDG_RUNTIME_DIR=tmp.name, XDG_CONFIG_HOME=tmp.name,
                        SRANIPAL_LINUX_FRAME_DIR=tmp.name, SRANIPAL_LINUX_OPENVR_LIBRARY=str(self.driver),
                        SRANIPAL_LINUX_CALIBRATION_BACKEND='openvr',
                        SRANIPAL_LINUX_USER_CONFIG=str(self.settings.path),
                        SRANIPAL_TEST_LIBRARY=str(Path(os.environ['SRANIPAL_TEST_LIBRARY']).resolve()),
                        PATH=os.pathsep.join((self.cli_dir, os.defpath)),
                        AGREEMENT_TEST_LOG=str(self.log), AGREEMENT_TEST_CLICKS=str(self.clicks))
        frame = EyeDataV2()
        frame.frame_sequence = 77
        publish(frame, self.root)
        stop = threading.Event()

        def stream():
            while not stop.wait(.04):
                publish(frame, self.root)

        writer = threading.Thread(target=stream)
        writer.start()
        self.addCleanup(writer.join)
        self.addCleanup(stop.set)

    def start_sdk(self, selector=0):
        process = subprocess.Popen([sys.executable, '-c', SDK_CLIENT, str(selector)], cwd=self.root, env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   start_new_session=True)

        def cleanup():
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=5)

        self.addCleanup(cleanup)
        return process

    def result(self, process):
        stdout, stderr = process.communicate(timeout=15)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertFalse(stderr.strip(), stderr)
        return json.loads(stdout)

    def assert_prompt(self, *, checked=False, calibrate=False, quit=False):
        events = self.log.read_text().splitlines()
        for label in ('initialize', 'vive.pro.eye.eula.prompt', 'vive.pro.eye.eula.background',
                      'show prompt', 'show background'):
            self.assertEqual(events.count(label), 1, events)
        self.assertEqual(events[-3:], ['destroy background', 'destroy prompt', 'shutdown'])
        self.assertEqual(events.count('show dashboard'), int(calibrate), events)
        self.assertEqual(events.count('acknowledge quit'), int(quit), events)
        textures = [event for event in events if event.startswith('texture ')]
        self.assertEqual(len(set(textures)), 2 if checked else 1, events)

    def test_unchecked_calibrate_ignored_then_later_leaves_legacy_sdk_unapproved(self):
        self.clicks.write_text(CALIBRATE + '\n' + LATER)
        self.assertEqual(self.result(self.start_sdk()), {'initial': 1035})
        self.assertEqual(self.settings.read(), EyeSettingsState(read_eula=1))
        self.assert_prompt()

    def test_checked_later_persists_default_profile_and_subsequent_client_skips_prompt(self):
        self.env.pop('SRANIPAL_LINUX_USER_CONFIG')
        self.settings = EyeSettings(self.root/'sranipal-linux/SRanipalConfig.ini')
        self.assertFalse(self.settings.path.exists())
        self.clicks.write_text(CONSENT + '\n' + LATER)
        self.assertEqual(self.result(self.start_sdk()), READY)
        self.assertEqual(self.settings.read(), EyeSettingsState(1, 1, 1))
        self.assert_prompt(checked=True)
        before = self.log.read_bytes()
        self.assertEqual(self.result(self.start_sdk()), READY)
        self.settings.update(enabled=False)
        self.assertEqual(self.result(self.start_sdk()), {'initial': 1034})
        self.assertEqual(self.log.read_bytes(), before)

    def test_competing_clients_and_checked_calibrate(self):
        self.settings.update(accepted=False)
        self.clicks.write_text(CONSENT + '\n' + CALIBRATE)
        gate = self.root / 'allow-input'
        self.env['AGREEMENT_TEST_GATE'] = str(gate)
        owner = self.start_sdk()
        deadline = time.monotonic() + 10
        while 'show prompt' not in self.log.read_text() and time.monotonic() < deadline:
            if owner.poll() is not None:
                break
            time.sleep(.02)
        self.assertIn('show prompt', self.log.read_text())
        try:
            self.assertEqual(self.result(self.start_sdk()), {'initial': 1035})
            self.assertEqual(self.settings.read(), EyeSettingsState())
        finally:
            gate.touch()
        self.assertEqual(self.result(owner), READY)
        self.assertEqual(self.settings.read(), EyeSettingsState(1, 1, 1))
        self.assert_prompt(checked=True, calibrate=True)

    def test_vr_quit_does_not_persist_unconfirmed_choice(self):
        self.clicks.write_text(CONSENT)
        self.assertEqual(self.result(self.start_sdk()), {'initial': 1035})
        self.assertFalse(self.settings.path.exists())
        self.assert_prompt(checked=True, quit=True)

    def test_v2_only_init_uses_its_reference_path_with_no_first_use_prompt(self):
        self.assertEqual(self.result(self.start_sdk(2)), READY)
        self.assertEqual(self.log.read_bytes(), b'')
        self.assertFalse(self.settings.path.exists())

    def test_sdk_finds_installed_sibling_dashboard_outside_client_path(self):
        prefix = self.root / 'install prefix'
        library = prefix / 'lib64/libSRanipal.so'
        entry = prefix / 'bin/sranipal-linux-dashboard'
        library.parent.mkdir(parents=True)
        entry.parent.mkdir()
        shutil.copyfile(self.env['SRANIPAL_TEST_LIBRARY'], library)
        entry.symlink_to(Path(self.cli_dir) / entry.name)
        self.env.update(SRANIPAL_TEST_LIBRARY=str(library), PATH=str(self.root))
        self.clicks.write_text(CONSENT + '\n' + LATER)
        self.assertEqual(self.result(self.start_sdk()), READY)
        self.assert_prompt(checked=True)
