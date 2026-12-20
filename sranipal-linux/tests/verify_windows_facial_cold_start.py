"""Initialize both lip SDKs through a private Rust host before any camera output.

Run with PYTHONPATH=src:tests:tools and the two directories containing the
original SRanipal.dll files. The Rust publication test exercises the real
producer's cold-start records. This probe controls their lifetime at the host.
"""
import argparse
from contextlib import contextmanager, ExitStack
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from unittest.mock import patch

from standalone_host_process import DEFAULT_HOST, standalone_host
from test_rust_facial_runtime import ROOT
import verify_lip_preview_lifetime as reference
from verify_windows_runtime_peer import build_probe


STAGES = [('missing', 'init', True), ('valid', 'read', True),
          ('missing', 'read', True), ('missing', 'release', True)]
PAIR_SIZE = sum(4 + ctypes.sizeof(typ) + reference.PIXELS + 2
                for _, typ, _, _, _ in reference.VERSIONS)


@contextmanager
def cold_outputs(frames):
    with ExitStack() as locks:
        record = locks.enter_context((frames / 'lip-both.ready').open('wb'))
        fcntl.flock(record, fcntl.LOCK_EX)
        record.write(b'SRLIPC01')
        record.flush()
        yield locks


def linux(sdk, root):
    frames, client = root / 'frames', root / 'client'
    client.mkdir(mode=0o700)
    populate = reference.populate
    with standalone_host(frames) as (_, ports), cold_outputs(frames) as locks:
        def update(sequence, version, _client_directory):
            populate(sequence, version, frames)
            if sequence == 2 and version == 2:
                locks.close()
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(ports[0])), patch.object(reference, 'populate', update):
            blob = reference.native(sdk, client, False)
    if list(client.glob('*.frame')):
        raise AssertionError('Local client frames would bypass the loopback host')
    return blob


def windows(sdk, root):
    hashes, env = build_probe(sdk, root)
    env.pop('DISPLAY', None)
    env.pop('WAYLAND_DISPLAY', None)
    frames = root / 'frames'
    with ExitStack() as stack:
        stack.callback(subprocess.run, ['wineserver', '-w'], env=env, timeout=15, check=True)
        stack.callback(subprocess.run, ['wineserver', '-k'], env=env, timeout=15, check=False)
        subprocess.run(['wineboot', '-i'], env=env, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90, check=True)
        _, ports = stack.enter_context(standalone_host(frames, master_port=8100, alive_port=8101))
        locks = stack.enter_context(cold_outputs(frames))
        child = subprocess.Popen([root / 'sr_runtime.exe', *map(str, ports), '--lip-preview-lifetime'],
                                 cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
        output = root / 'lip-preview.bin'
        try:
            for sequence, (_, action, want) in enumerate(STAGES, 1):
                for version in (1, 2):
                    reference.populate(sequence, version, frames)
                if sequence == 2:
                    locks.close()
                child.stdin.write(f'{action} {int(want)}\n')
                child.stdin.flush()
                deadline = time.monotonic() + 30
                while not output.exists() or output.stat().st_size < sequence * PAIR_SIZE:
                    if child.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError(f'Original SDK did not finish {action} (exit {child.poll()})')
                    time.sleep(.005)
            child.stdin.close()
            if child.wait(timeout=15):
                raise RuntimeError(f'Windows SDK probe exited {child.returncode}')
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=15)
    return hashes['SRanipal'], output.read_bytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('windows_sdks', nargs=2, type=Path)
    parser.add_argument('--linux-sdk', default=ROOT / 'build/native/libSRanipal.so', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp, patch.object(reference, 'STAGES', STAGES):
        root = Path(tmp)
        local = linux(args.linux_sdk, root)
        rows = reference.check(local, hosted=True)
        sdks = []
        for i, original in enumerate(args.windows_sdks):
            build = root / str(i)
            build.mkdir()
            sdk_hash, output = windows(original, build)
            if output != local:
                raise AssertionError('The public lip SDK outputs differed')
            sdks.append(sdk_hash)
    if len(set(sdks)) != 2:
        raise ValueError('Two distinct original SDKs are required')
    print(json.dumps(dict(scope='Offline cold-camera records and synthetic frames through the standalone Rust host. '
                                'The camera and acquisition service are simulated.',
                          windows_sdk_sha256=sdks, linux_sdk_sha256=hashlib.sha256(args.linux_sdk.read_bytes()).hexdigest(),
                          rust_host_sha256=hashlib.sha256(DEFAULT_HOST.read_bytes()).hexdigest(),
                          normalized_public_reads_sha256=hashlib.sha256(local).hexdigest(),
                          initial_both_versions=0, reads=rows), indent=2))


if __name__ == '__main__':
    main()
