from pathlib import Path
import os
import subprocess
import shutil
import shlex
import tempfile
import unittest


class HeadsetIdentityTests(unittest.TestCase):
    @staticmethod
    def usb_hid(directory, index, product, descriptor):
        root = Path(directory)/'sys'
        usb = root/'devices'/f'1-{index}'
        hid = usb/'interface'/'hid'
        hid.mkdir(parents=True)
        (usb/'idVendor').write_text('0bb4\n')
        (usb/'idProduct').write_text('0309\n')
        (usb/'product').write_text(product+'\n')
        (hid/'report_descriptor').write_bytes(descriptor)
        return hid

    def build_fixture(self, directory, flags=()):
        root = Path(__file__).resolve().parents[1]
        exe = Path(directory) / 'headset-identity'
        subprocess.run(['cc', *flags, f'-DSR_SYSFS_ROOT="{directory}/sys"', '-Wall', '-Wextra',
                        '-Werror', '-pthread', '-I', root/'native', root/'native/sranipal_linux.c',
                        root/'native/headset_identity.c', root/'native/headset_sysfs.c',
                        root/'native/user_config.c', root/'tests/native/headset_identity.c',
                        '-Wl,--wrap=open,--wrap=ioctl,--wrap=fstat,--wrap=close,--wrap=dlopen,--wrap=dlsym,--wrap=dlclose',
                        '-ldl', '-o', exe], check=True)
        return exe

    def run_fixture(self, flags=()):
        with tempfile.TemporaryDirectory() as directory:
            exe = self.build_fixture(directory, flags)
            if flags:
                real_hid = self.usb_hid(directory, 7, 'VIVE Pro', bytes.fromhex('06 00 ff 09 01 a1 01 c0'))
                char = Path(directory)/'sys/dev/char/240:7'
                char.mkdir(parents=True)
                (char/'device').symlink_to(real_hid)
                (real_hid.parents[1]/'product').write_text('Different model\n')
                subprocess.run([exe, '0', '1', '0'], check=True,
                               env={**os.environ, 'SR_TEST_HIDAPI_SEVEN':'1'})
                (real_hid.parents[1]/'product').unlink()
                subprocess.run([exe, '-1', '1', '0'], check=True,
                               env={**os.environ, 'SR_TEST_HIDAPI_SEVEN':'1'})
                (real_hid.parents[1]/'product').write_text('VIVE Pro\n')
            subprocess.run([exe], check=True)

    def test_get_feature_before_tracking_initialization(self):
        self.run_fixture()

    def test_sysfs_discovery_without_hidapi(self):
        descriptor = bytes.fromhex('06 00 ff 09 01 a1 01 c0')
        with tempfile.TemporaryDirectory() as directory:
            exe = self.build_fixture(directory)
            root = Path(directory)/'sys'
            entries = root/'class/hidraw'
            entries.mkdir(parents=True)
            char = root/'dev/char/240:7'
            char.mkdir(parents=True)

            def add(index, product, report):
                hid = self.usb_hid(directory, index, product, report)
                node = entries/f'hidraw{index}'
                node.mkdir()
                (node/'device').symlink_to(hid)
                return hid

            def check(result, opens, features):
                subprocess.run([exe, str(result), str(opens), str(features)], check=True)

            check(-1, 0, 0)
            other = add(8, 'VIVE Pro Eye', descriptor)
            target = add(7, 'VIVE Pro', descriptor)
            (char/'device').symlink_to(target)
            check(1, 1, 1)
            from sranipal_linux.frames import EyeDataV2, publish
            frame_dir = Path(directory)/'frames'
            publish(EyeDataV2(), frame_dir)
            subprocess.run([exe, '-1', '1', '0'], check=True, env={
                **os.environ, 'SR_TEST_DENY_HID':'1', 'SR_TEST_PUBLISHED':'1',
                'SRANIPAL_LINUX_FRAME_DIR':str(frame_dir)})
            report = target/'report_descriptor'
            # An extended Usage and a pushed global Usage Page are both valid.
            for valid in ('0b 01 00 00 ff a1 01 c0', 'a4 06 00 ff 09 01 a1 01 c0 b4'):
                report.write_bytes(bytes.fromhex(valid))
                check(1, 1, 1)
            for invalid in (descriptor[:-1], descriptor+b'\xb4', bytes.fromhex('05 01 09 01 a1 01 c0'),
                            descriptor+b'\xfe\x04', descriptor+bytes(4096)):
                report.write_bytes(invalid)
                check(-1, 0, 0)
            report.write_bytes(descriptor)
            (other.parents[1]/'product').write_text('VIVE Pro\n')
            check(0, 0, 0)
            (other.parents[1]/'idProduct').write_text('030a\n')
            check(1, 1, 1)
            # The node was reassigned between scanning the class and opening it.
            (char/'device').unlink()
            (char/'device').symlink_to(other)
            check(0, 1, 0)

    def test_hidraw_collection_discovery(self):
        if not shutil.which('pkg-config'):
            self.skipTest('hidapi-hidraw development files unavailable')
        flags = subprocess.run(['pkg-config', '--cflags', 'hidapi-hidraw >= 0.13'],
                               capture_output=True, text=True)
        if flags.returncode:
            self.skipTest('hidapi-hidraw development files unavailable')
        self.run_fixture(['-DSR_HAVE_HIDAPI', *shlex.split(flags.stdout)])
