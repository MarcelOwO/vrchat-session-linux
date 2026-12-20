import codecs
from concurrent.futures import ProcessPoolExecutor
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.dashboard_settings import EyeSettings, EyeSettingsState


def save_setting(path, field):
    EyeSettings(path).update(**{field: 1})


class DashboardSettingsTests(unittest.TestCase):
    def test_dashboard_reads_raw_profile_integers_from_first_matching_section(self):
        # Cases include GetPrivateProfileInt's signed DWORD, truncation, quote,
        # decimal, binary, octal, hex and trailing text behavior.
        cases = {'0X10': 0, '0x10': 16, '010': 10, '0o10': 8, '0b10': 2,
                 ' "-2"  ': -2, "'1' ; note": 0, '0xFFFFFFFF': -1, '1.5': 1,
                 '4294967296': 0, '  +2 ;note': 2, 'true': 0, '0' * 29 + '1': 0}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'profile'
            settings = EyeSettings(path)
            for entry, value in cases.items():
                with self.subTest(entry=entry):
                    path.write_bytes(('[ UserConfig ] ;section\nAcceptEULA = ' + entry
                                     + '\nAcceptEULA=91\n[UserConfig]\nEnableEyeTracking=1\n').encode())
                    self.assertEqual(settings.read(), EyeSettingsState(accepted=value))

    def test_missing_profile_read_is_passive_and_default_matches_sdk_location(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp, XDG_CONFIG_HOME='relative'):
            os.environ.pop('SRANIPAL_LINUX_USER_CONFIG', None)
            settings = EyeSettings.from_environment()
            self.assertEqual(settings.path, Path(tmp) / '.config/sranipal-linux/SRanipalConfig.ini')
            self.assertEqual(settings.read(), EyeSettingsState())
            self.assertFalse(settings.path.parent.exists())
            with patch.dict(os.environ, XDG_CONFIG_HOME=tmp):
                self.assertEqual(EyeSettings.from_environment().path, Path(tmp) / 'sranipal-linux/SRanipalConfig.ini')
            with patch.dict(os.environ, SRANIPAL_LINUX_USER_CONFIG=tmp + '/explicit.ini'):
                self.assertEqual(EyeSettings.from_environment().path, Path(tmp) / 'explicit.ini')
            self.assertEqual(settings.update(read_eula=True), EyeSettingsState(read_eula=1))
            self.assertEqual(settings.path.read_bytes(), b'[UserConfig]\nReadEULA=1\n')
            self.assertEqual(stat.S_IMODE(settings.path.stat().st_mode), 0o600)

    def test_encoding_case_comments_unknown_keys_and_link_survive_edit(self):
        before = ('; jalapeño\r\n[ uSeRconfig ]\r\n  enableeyetracking \t=  0  ; my note\r\n'
                  'Unexpected=unchanged\r\n[RuntimeConfig]\r\nPortMaster=1000')
        after = before.replace('  0  ;', '  1  ;').replace('[RuntimeConfig]', 'AcceptEULA=1\r\n[RuntimeConfig]')
        with tempfile.TemporaryDirectory() as tmp:
            path, alias = Path(tmp) / 'profile', Path(tmp) / 'selected.ini'
            alias.symlink_to(path)
            settings = EyeSettings(alias)
            for encoding, bom in [('latin-1', b''), ('utf-8', b''), ('utf-8', codecs.BOM_UTF8),
                                  ('utf-16-le', codecs.BOM_UTF16_LE), ('utf-16-be', codecs.BOM_UTF16_BE)]:
                with self.subTest(encoding=encoding, bom=bom):
                    path.write_bytes(bom + before.encode(encoding))
                    path.chmod(0o640)
                    self.assertEqual(settings.update(enabled=True, accepted=1), EyeSettingsState(0, 1, 1))
                    self.assertTrue(alias.is_symlink())
                    self.assertEqual(path.read_bytes(), bom + after.encode(encoding))
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
                    settings.update(enabled=False)
                    self.assertEqual(settings.read(), EyeSettingsState(0, 1, 0))

    def test_concurrent_writers_and_failed_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'profile'
            path.write_text('[Other]\nReadEULA=999')
            with ProcessPoolExecutor(3) as workers:
                jobs = [workers.submit(save_setting, path, field) for field in ('read_eula', 'accepted', 'enabled')]
                for job in jobs:
                    job.result(10)
            self.assertEqual(EyeSettings(path).read(), EyeSettingsState(1, 1, 1))
            before = path.read_bytes()
            self.assertTrue(before.startswith(b'[Other]\nReadEULA=999\n[UserConfig]\n'))
            with patch('os.replace', side_effect=OSError('disk error')), self.assertRaisesRegex(OSError, 'disk error'):
                EyeSettings(path).update(accepted=False)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_invalid_inputs_never_overwrite_the_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'profile'
            settings = EyeSettings(path)
            for data in [b'\xff\xfex', b'no\x00text', b'#' * (1024*1024 + 1)]:
                path.write_bytes(data)
                with self.assertRaises(ValueError):
                    settings.update(enabled=False)
                self.assertEqual(path.read_bytes(), data)
            for bad in [-1, 2, '1', .5]:
                with self.assertRaises(ValueError):
                    settings.update(accepted=bad)

    @unittest.skipUnless(os.getenv('SRANIPAL_TEST_LIBRARY'), 'Build the native SDK')
    def test_native_sdk_observes_default_profile_written_by_another_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, XDG_CONFIG_HOME=tmp, XDG_RUNTIME_DIR=tmp, SRANIPAL_LINUX_FRAME_DIR=tmp)
            for key in ('SRANIPAL_LINUX_USER_CONFIG', 'SRANIPAL_LINUX_EYE_ENABLED', 'SRANIPAL_LINUX_AUTOSTART',
                        'SRANIPAL_LINUX_MASTER_PORT', 'SRANIPAL_LINUX_RUNTIME_CONFIG'):
                env.pop(key, None)
            # This child owns an independent SDK cache. Nothing in it contacts a headset.
            code = """
import ctypes, os, subprocess, sys
from sranipal_linux.dashboard_settings import EyeSettings
lib = ctypes.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
settings = EyeSettings.from_environment()
def write(**values):
    subprocess.run([sys.executable, '-c',
        'from sranipal_linux.dashboard_settings import EyeSettings; EyeSettings.from_environment().update(**'
        + repr(values) + ')'], check=True)
assert not settings.path.exists()
assert lib.EyeCalibration_Initial(None) == 1034
write(accepted=True, enabled=False)
assert lib.EyeCalibration_Initial(None) == 1034
assert lib.GetEyeParameter(None) == 1034
write(enabled=True)
assert lib.GetEyeParameter(None) == 1034
assert lib.EyeCalibration_Initial(None) == 1004
assert lib.GetEyeParameter(None) != 1034
settings.path.write_text("[ UserConfig ] ;imported\\r\\nAcceptEULA='1'\\r\\nEnableEyeTracking=0x1 ;note\\r\\n")
assert lib.Initial(0, None) == 1023
assert lib.EyeCalibration_Initial(None) == 1004
settings.path.unlink()
assert lib.EyeCalibration_Initial(None) == 1034
"""
            subprocess.run([sys.executable, '-c', code], env=env, check=True, timeout=10)
