"""Check hosted and file-backed SDK callbacks with the Windows client under Wine."""
import argparse
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.frames import EyeDataV2, LipWire, LipWireV1, Verbose, publish as publish_frame
from sranipal_linux.runtime_host import RuntimeHost
from verify_windows_runtime_peer import build_probe
from standalone_host_process import standalone_host


SEQUENCES = (700, 701, 702, 702, 703, 704, 705, 706)


class FileInputs:
    """Keep one known SDK snapshot available while the client visits six modules."""

    def __init__(self):
        self.eye = EyeDataV2()
        self.eye.frame_sequence, self.eye.timestamp = 93, 744
        self.eye.verbose.left.openness = .375
        eye_image = bytes((5*i+7) % 256 for i in range(20000))
        self.face_image = bytes((3*i+7) % 256 for i in range(320000))
        self.eye_aux = (bytes(self.eye.verbose) + struct.pack('<6f', *range(6)) + eye_image
                        + struct.pack('<30f', *(i / 32 for i in range(30))))
        self.lips = (LipWireV1(), LipWire())
        for frame in self.lips:
            frame.frame, frame.time = 94, 752
            for i in range(len(frame.weights)):
                frame.weights[i] = (i + 1) / len(frame.weights)

    def publish(self):
        publish_frame(self.eye, eye_aux=self.eye_aux)
        for lip in self.lips:
            publish_frame(lip, preview=self.face_image)


class ModuleInputs:
    def attach_hosted_eye(self, engine):
        self.eye = engine

    def attach_hosted_facial(self, engine):
        self.face = engine

    def publish(self):
        eye_image = bytes((5*i+7) % 256 for i in range(20000))
        face_image = bytes((3*i+7) % 256 for i in range(320000))
        verbose = Verbose()
        verbose.left.validity = verbose.right.validity = 3
        verbose.left.direction.x = .25
        for sequence in range(1, 41):
            stamp = sequence * 8
            sample = HtcCallbackSample(sequence, stamp, bytes(verbose))
            self.eye.feed(sample, eye_image, (.95, .42, .73, .3, .6),
                          sequence=sequence, timestamp_ms=stamp, gaze_time=stamp/1000,
                          published_ns=time.monotonic_ns())
            self.face.feed(face_image, (.95,) + (.4,)*29, timestamp_ms=stamp,
                           published_ns=time.monotonic_ns())
        for engine, kinds in ((self.eye, (12, 14)), (self.face, (10, 15))):
            for kind in kinds:
                snapshot = engine.read(kind)
                if snapshot is None or not any(snapshot.fields[0]):
                    raise AssertionError(f'Module {kind} has no nonzero expression output')


def verify(directory, version, host_executable=None):
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=tmp), ExitStack() as servers:
        root = Path(tmp)
        hashes, env = build_probe(directory, root)
        modules = version in ('modules', 'files')
        if modules:
            runtime = FileInputs() if version == 'files' else ModuleInputs()
            kinds = (9, 10, 15, 11, 12, 14)
            probe_mode = '--module-callbacks'
        else:
            session = SimpleNamespace(decode_timed_htc_sample=lambda packet: packet.sample, close=lambda: None)
            runtime = EyeRuntime(session, association='wearable-only')
            kinds = (11, 12, 14)
            probe_mode = f'--callback-v{version}'
        service = SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=runtime)
        host = None if host_executable else RuntimeHost(service, module_types=kinds)

        def publish(sequence, stamp, x):
            verbose = Verbose()
            verbose.left.validity = 3
            verbose.left.direction.x = x
            sample = HtcCallbackSample(sequence, stamp, bytes(verbose))
            runtime.consume(SimpleNamespace(message=SimpleNamespace(opcode=0x505), sample=sample))

        try:
            # This client accepts four-digit service ports.
            if host_executable:
                runtime.publish()
                _, (master, alive) = servers.enter_context(standalone_host(
                    root, executable=host_executable, master_port=8100, alive_port=8101))
            else:
                for port in range(8100, 9000, 2):
                    try:
                        master, alive = host.start(port, port+1)
                        break
                    except OSError as error:
                        if error.errno != errno.EADDRINUSE:
                            raise
                else:
                    raise RuntimeError('No available reference port pair')
            with subprocess.Popen([root/'sr_runtime.exe', str(master), str(alive), probe_mode],
                                  cwd=root, env=env, stdout=subprocess.PIPE, text=True) as child:
                try:
                    deadline = time.monotonic() + 45
                    sent = False
                    next_refresh = time.monotonic() if host_executable else None
                    while child.poll() is None:
                        if time.monotonic() >= deadline:
                            child.kill()
                            output, _ = child.communicate(timeout=5)
                            raise TimeoutError(f'Windows callback v{version} timed out: '
                                               f'registered={(root/"registered").exists()}, burst_sent={sent}, '
                                               f'output={output!r}')
                        if not sent and (root/'send-modules').is_file():
                            runtime.publish()
                            (root/'modules-ready').touch()
                            sent = True
                            if version == 'files':
                                next_refresh = time.monotonic() + .15
                        elif next_refresh is not None and time.monotonic() >= next_refresh:
                            runtime.publish()
                            next_refresh = time.monotonic() + .15
                        elif not sent and (root/'send-burst').is_file():
                            for i, sequence in enumerate(SEQUENCES):
                                publish(sequence, 1000+i, i/16)
                            sent = True
                        elif not sent and (root/'registered').is_file():
                            publish(100, 100, 0.)
                        time.sleep(.01)
                    output = child.stdout.read().splitlines()
                    if child.returncode or not sent:
                        raise RuntimeError(f'Windows callback probe exited {child.returncode}: {output}')
                finally:
                    if child.poll() is None:
                        child.kill()
            backends = ({'standalone_host': str(host_executable)} if host_executable else
                        {key: getattr(host, key) for key in ('registry_backend', 'callback_backend',
                         'output_backend', 'control_backend', 'transport_backend')})
            return {'sdk_sha256': hashes['SRanipal'], 'client_sha256': hashes['ViveSR_Client'],
                    'callback_version': version, **backends,
                    'probe_output': output, **({'module_kinds': kinds} if modules else
                                               {'expected_sequences_per_version': SEQUENCES})}
        finally:
            if host is not None:
                host.close()
            if not modules:
                runtime.close()
            subprocess.run(['wineserver', '-k'], env=env, timeout=15, check=False)
            subprocess.run(['wineserver', '-w'], env=env, timeout=15, check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sdk_directories', type=Path, nargs='+')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--module-outputs', action='store_true',
                       help='Compare six hosted module callbacks with synchronous ViveSR_GetMultiData')
    modes.add_argument('--file-outputs', action='store_true',
                       help='Compare six callbacks from published SDK frame files with ViveSR_GetMultiData')
    parser.add_argument('--standalone-host', type=Path,
                        help='Run this native host executable for the file-backed comparison on private ports 8100 and 8101')
    args = parser.parse_args()
    if args.standalone_host and not args.file_outputs:
        parser.error('--standalone-host requires --file-outputs')
    if args.module_outputs or args.file_outputs:
        versions = ('files',) if args.file_outputs else ('modules',)
        checks = ('Register both cameras and all four predictors using generated eye and facial data. '
                  'For each module compare the original client callback with its synchronous field read, '
                  'including the complete patterned camera image.')
    else:
        versions = (1, 2)
        checks = ('The public eye v1/v2 callbacks each receive eight ordered samples from the camera, '
                  'including one repeated sequence with a distinct timestamp and gaze.')
    print(json.dumps({'scope': 'Isolated Wine process loading each supplied Windows SDK and ViveSR client.',
                      'checks': checks, 'hardware_tested': False,
                      'trials': [verify(p, v, args.standalone_host) for p in args.sdk_directories for v in versions]}, indent=2))
