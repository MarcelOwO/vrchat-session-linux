"""Run the production native eye command against private, file-backed /sys and /dev trees."""
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


EXE = Path(__file__).resolve().parents[1] / 'rust/target/release/sranipal-eye'
BWRAP = shutil.which('bwrap')


@unittest.skipUnless(BWRAP and EXE.is_file(), 'Build sranipal-eye and install bubblewrap')
class IsolatedEyeCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Mount the runtime libraries and executable. The child has no host
        # /sys, USB nodes, home directory, network or tracking sockets.
        cls.wrapper = [BWRAP, '--unshare-all', '--die-with-parent', '--clearenv',
                       '--ro-bind', '/usr', '/usr', '--ro-bind-try', '/lib', '/lib',
                       '--ro-bind-try', '/lib64', '/lib64', '--dev', '/dev',
                       '--dir', '/tmp', '--setenv', 'HOME', '/tmp', '--chdir', '/tmp']
        probe = subprocess.run([*cls.wrapper, '/usr/bin/true'], capture_output=True, timeout=5)
        if probe.returncode:
            raise unittest.SkipTest(f'Private mount namespace unavailable: {probe.stderr.decode().strip()}')

    def command(self, root, *options):
        for name in ['sys/bus/usb/devices', 'bus/001', 'frames']:
            (root / name).mkdir(mode=0o700, parents=True, exist_ok=True)
        return [*self.wrapper, '--ro-bind', EXE, '/eye', '--ro-bind', root / 'sys', '/sys',
                '--dir', '/dev/bus', '--bind', root / 'bus', '/dev/bus/usb',
                '--bind', root / 'frames', '/frames', '/eye', '--live', '--frame-dir', '/frames',
                *options]

    def test_missing_ambiguous_and_busy_device_paths(self):
        with tempfile.TemporaryDirectory(prefix='srl-eye-command-') as directory:
            root = Path(directory)
            entries = root / 'sys/bus/usb/devices'
            frames = root / 'frames'
            bus = root / 'bus'
            args = self.command(root)

            def failed():
                result = subprocess.run(args, capture_output=True, text=True, timeout=8)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                return json.loads(result.stdout)

            def candidate(name, device):
                entry = entries / name
                entry.mkdir()
                for field, value in [('idVendor', '2104'), ('idProduct', '020f'),
                                     ('busnum', '1'), ('devnum', str(device))]:
                    (entry / field).write_text(value + '\n')

            missing = failed()
            self.assertIn('NotFound', missing['error'])
            candidate('1-2.3', 7)
            # Pathname alone cannot identify a USB device. The real system
            # adapter checks the open descriptor before it claims the interface.
            node = bus / '001/007'
            sentinel = b'wrong descriptor' * 2
            node.write_bytes(sentinel)
            invalid = failed()
            self.assertIn('Open', invalid['error'])
            self.assertEqual(node.read_bytes(), sentinel)
            candidate('1-2.4', 8)
            ambiguous = failed()
            self.assertIn('Ambiguous', ambiguous['error'])
            self.assertFalse((frames / 'eye.frame').exists())
            with (frames / '.eye.lock').open('rb') as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                (frames / 'eye.frame').write_bytes(b'current producer frame')
                busy = failed()
                self.assertEqual((frames / 'eye.frame').read_bytes(), b'current producer frame')
            self.assertIn('writer', busy['error'])
            self.assertEqual(busy['stage'], 'reserve_output')


    def test_discovery_and_explicit_reconnect_limits_without_devices(self):
        cases = [
            # Learning the identity requires the first subscription to succeed.
            (['--device-wait', '.05', '--wake-on-discovery', '--reconnect-after-streaming'], 1, 0),
            (['--reconnect', '--sysfs-name', '1-2.3', '--expected-unit-serial', 'test-unit',
              '--reconnect-attempts', '2', '--reconnect-interval', '.01'], 3, 2),
        ]
        for flags, generations, retries in cases:
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                run = subprocess.run(self.command(root, *flags), capture_output=True, text=True, timeout=5)
                self.assertNotEqual(run.returncode, 0, run.stdout)
                report = json.loads(run.stdout)
                self.assertIn('NotFound', report['error'])
                self.assertEqual((report['generations'], report['reconnect_attempts']), (generations, retries))
                self.assertEqual(report['total_frames_published'], 0)
                self.assertFalse((root / 'frames' / 'eye.frame').exists())

    def test_sigterm_ends_discovery_and_releases_the_output_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = self.command(root, '--device-wait', '30', '--wake-on-discovery', '--reconnect-after-streaming')
            namespace_end = args.index('/eye', args.index('/frames') + 1)
            # Send SIGTERM inside the PID namespace after its private writer
            # lock appears, so the test cannot signal a host tracker process.
            command = """
                "$@" &
                child=$!
                while [ ! -e /frames/.eye.lock ]; do
                    kill -0 "$child" || exit 6
                    sleep .005
                done
                kill -TERM "$child" && wait "$child"
            """
            run = subprocess.run([*args[:namespace_end], '/usr/bin/sh', '-c', command, 'trial',
                                  *args[namespace_end:]], capture_output=True, text=True, timeout=5)
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual(report['outcome'], 'stopped')
            self.assertIsNone(report['error'])
            self.assertEqual(report['total_frames_published'], 0)
            with (root / 'frames' / '.eye.lock').open('rb') as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


if __name__ == '__main__':
    unittest.main()
