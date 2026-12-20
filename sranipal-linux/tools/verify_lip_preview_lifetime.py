#!/usr/bin/env python3
"""Compare caller-owned lip records and preview bytes after success, loss, release and recovery."""
import argparse
import ctypes as C
import errno
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.frames import LipDataV1, LipDataV2, LipWireV1, LipWire, publish
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests
from verify_windows_runtime_peer import build_probe

# (camera output, SDK lifecycle action, caller requests image)
STAGES = [('valid', 'cold', True), ('valid', 'init', True), ('weights_only', 'read', True),
          ('weights_only', 'read', False), ('stale', 'read', True), ('stale', 'read', False),
          ('missing', 'read', True), ('valid', 'read', True), ('valid', 'release', True),
          ('valid', 'init', True)]
VERSIONS = [(1, LipDataV1, LipWireV1, 'lip-v1', 'GetLipData'), (3, LipDataV2, LipWire, 'lip', 'GetLipData_v2')]
PIXELS = 320000


def preview(sequence, version):
    return bytes((i + sequence * 11 + version) % 256 for i in range(256)) * 1250


def wire_frame(sequence, version):
    wire = VERSIONS[version-1][2]
    frame = wire(frame=sequence, time=sequence * 17 + version)
    frame.weights[:] = [(sequence + i + version) / 128 for i in range(len(frame.weights))]
    return frame


def populate(sequence, version, directory):
    source = STAGES[sequence - 1][0]
    name = VERSIONS[version-1][3]
    if source == 'missing':
        (directory/f'{name}.frame').unlink(missing_ok=True)
    else:
        image = None if source == 'weights_only' else preview(sequence, version)
        stamp = time.monotonic_ns() - (2_000_000_000 if source == 'stale' else 0)
        with patch('sranipal_linux.frames.time', SimpleNamespace(monotonic_ns=lambda: stamp)):
            publish(wire_frame(sequence, version), directory, preview=image)


def seed(typ, sequence, version, want):
    fill = 0x80 + 2 * sequence + version
    frame, buf = typ(), (C.c_ubyte * (PIXELS+2))()
    C.memset(C.byref(frame), fill, C.sizeof(frame))
    C.memset(buf, fill, len(buf))
    frame.image = C.addressof(buf)+1 if want else None
    return frame, buf


def native(sdk, directory, hosted):
    api = C.CDLL(str(sdk.resolve()))
    runtime = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), module_types=(9, 10, 15)) if hosted else None
    env = dict(SRANIPAL_LINUX_FRAME_DIR=str(directory))
    if runtime:
        port, _ = runtime.start(0, 0)
        env['SRANIPAL_LINUX_MASTER_PORT'] = str(port)
    result = bytearray()
    try:
        with patch.dict(os.environ, env):
            for seq, (_, action, want) in enumerate(STAGES, 1):
                for version, (kind, typ, _, _, getter) in enumerate(VERSIONS, 1):
                    populate(seq, version, directory)
                    if action == 'init' and api.Initial(kind, None):
                        raise RuntimeError(f'Native SDK initialization failed for {getter}')
                    if action == 'release' and api.Release(kind):
                        raise RuntimeError(f'Native SDK release failed for {getter}')
                    frame, buf = seed(typ, seq, version, want)
                    pointer = frame.image
                    status = getattr(api, getter)(C.byref(frame))
                    if frame.image != pointer:
                        raise AssertionError(f'Native getter replaced image pointer at frame {seq}')
                    frame.image = None
                    result.extend(struct.pack('<i', status) + bytes(frame) + bytes(buf))
            api.Release(3)
            api.Release(1)
    finally:
        api.SRanipalLinux_DestroyRuntimeConnection()
        if runtime:
            runtime.close()
    return result


def windows(sdk, root):
    hashes, env = build_probe(sdk, root)
    directory = root/'frames'
    host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), module_types=(9, 10, 15))
    phases = [i for i, (_, action, _) in enumerate(STAGES, 1) if action not in ('cold', 'release')]
    reads = {10: [], 15: []}
    handle = ContextRequests.handle

    def serve(context, packet):
        header = RuntimeRequestHeader.decode(packet[:14])
        kind = host._module_registry.kind_for_handle(header.field0)
        if header.command == 17 and kind in reads:
            sequence = phases[len(reads[kind])]
            reads[kind].append(sequence)
            populate(sequence, 1 if kind == 10 else 2, directory)
        return handle(context, packet)

    try:
        for port in range(8100, 9999, 2):
            try:
                master, alive = host.start(port, port+1)
                break
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
        else:
            raise RuntimeError('No available four-digit port pair')
        with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(directory)), patch.object(ContextRequests, 'handle', serve):
            for version in (1, 2):
                populate(1, version, directory)
            script = ''.join(f'{action} {int(want)}\n' for _, action, want in STAGES)
            child = subprocess.run([root/'sr_runtime.exe', str(master), str(alive), '--lip-preview-lifetime'],
                                   cwd=root, env=env, input=script, text=True, capture_output=True, timeout=100)
            if child.returncode:
                raise RuntimeError(f'Windows SDK probe exited {child.returncode}: {child.stdout} {child.stderr}')
        if any(seqs != phases for seqs in reads.values()):
            raise AssertionError(f'Unexpected Windows getter requests by predictor: {reads}')
        return (root/'lip-preview.bin').read_bytes(), hashes['SRanipal']
    finally:
        host.close()
        subprocess.run(['wineserver', '-k'], env=env, check=False, timeout=15)
        subprocess.run(['wineserver', '-w'], env=env, check=True, timeout=15)


def check(blob, hosted):
    offset = 0
    rows = []
    for seq, (source, action, want) in enumerate(STAGES, 1):
        row = dict(sequence=seq, camera=source, action=action, requested_preview=want)
        expected_status = 0
        if action in ('cold', 'release'):
            expected_status = -2
        elif source in ('missing', 'stale') or (source == 'weights_only' and want and hosted):
            expected_status = 13
        for version, (_, typ, _, _, _) in enumerate(VERSIONS, 1):
            status, = struct.unpack_from('<i', blob, offset)
            offset += 4
            frame, buffer = seed(typ, seq, version, False)
            if status != expected_status:
                raise AssertionError(f'sequence {seq} lip v{version}: status {status}, expected {expected_status}')
            if status == 0:
                source_frame = wire_frame(seq, version)
                frame.frame, frame.time = source_frame.frame, source_frame.time
                frame.weights[:] = source_frame.weights[:]
                if want and source == 'valid':
                    C.memmove(C.addressof(buffer)+1, preview(seq, version), PIXELS)
            for expected, field in ((bytes(frame), 'record'), (bytes(buffer), 'preview and boundary bytes')):
                if blob[offset:offset+len(expected)] != expected:
                    raise AssertionError(f'sequence {seq} lip v{version} {field} differs')
                offset += len(expected)
        row['status_both_versions'] = expected_status
        row['record'] = 'updated' if expected_status == 0 else 'preserved'
        row['preview'] = 'updated' if expected_status == 0 and want and source == 'valid' else 'preserved'
        rows.append(row)
    if offset != len(blob):
        raise AssertionError('Unexpected trailing getter capture bytes')
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('linux_sdk', type=Path)
    parser.add_argument('windows_sdk', type=Path, nargs='+')
    args = parser.parse_args()
    tested = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        hosted = native(args.linux_sdk, root/'native-hosted', True)
        hosted_rows = check(hosted, True)
        files = native(args.linux_sdk, root/'native-files', False)
        file_rows = check(files, False)
        for i, sdk in enumerate(args.windows_sdk):
            build = root/str(i)
            build.mkdir()
            reference, sdk_hash = windows(sdk, build)
            check(reference, True)
            if reference != hosted:
                raise AssertionError('Hosted Linux and Windows normalized byte streams differ')
            tested.append(dict(sdk_sha256=sdk_hash, normalized_capture_sha256=hashlib.sha256(reference).hexdigest()))
    print(json.dumps(dict(windows_sdks=tested, linux_sdk_sha256=hashlib.sha256(args.linux_sdk.read_bytes()).hexdigest(),
                          linux_hosted_capture_sha256=hashlib.sha256(hosted).hexdigest(),
                          linux_file_capture_sha256=hashlib.sha256(files).hexdigest(),
                          hosted_cases=hosted_rows, standalone_difference=[row for i,row in enumerate(file_rows) if row != hosted_rows[i]],
                          checked='Public v1/v2 getters under Wine and Linux. Every record byte including padding, unchanged caller image pointer, 320000 preview bytes and both guard bytes checked at each step. Staleness was simulated by aging the published frame by two seconds on a Linux host. No physical camera or original Windows acquisition service.'), indent=2))


if __name__ == '__main__':
    main()
