#!/usr/bin/env python3
"""Compare lip SDK getters frame by frame across loss/reacquisition on generated images."""
import argparse
import ctypes as C
import errno
import gc
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from lip_oracle import LipOracle
from verify_model_convolutions import reference_kernels
from verify_preprocessing_reference import reference
from verify_windows_runtime_peer import build_probe
from sranipal_linux.frames import LipDataV1, LipDataV2, LipWireV1, LipWire, publish
from sranipal_linux.legacy_tvm import LegacyModel
from sranipal_linux.lip_tracker import LipTrackerDual
from sranipal_linux.model_assets import asset_root
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests

ROOT = Path(__file__).resolve().parents[1]
# Valid model input remains available throughout. Loss refers to the model's
# face-presence decision, independently of camera transport failure or timeout.
PHASES = [('acquire', 18, 38), ('loss', 90, 34), ('reacquire', 55, 42),
          ('second_loss', 90, 31), ('second_reacquisition', 18, 40)]


def packed_image(radius):
    y, x = np.indices((400, 800))
    mouth = ((x % 400 - 195 - 20 * (x // 400)) / 133)**2 + ((y - 203) / radius)**2 < 1
    return np.where(mouth, 25, 180 + x // 16).astype(np.uint8)


def predictions(runtime, assets):
    model_dir = assets / 'model/LPrediction'
    model = LegacyModel(model_dir/'lip_opencl.json', model_dir/'lip_opencl.params', backend='python')
    images = {radius: packed_image(radius) for _, radius, _ in PHASES}
    with reference_kernels([('lip', runtime/'model/LPrediction/lip_opencl.dll')]) as (_, graph):
        raw = {radius: graph(model, reference(image, 'lip')).reshape(30) for radius, image in images.items()}
    original = [LipOracle(runtime/'LPredictionModule.dll', version=v) for v in (1, 2)]
    linux = LipTrackerDual(assets)
    frames, gated = [], []
    for phase, radius, length in PHASES:
        start = len(frames) + 1
        active = [[], []]
        for _ in range(length):
            seq = len(frames) + 1
            timestamp = seq * 17
            actual = linux.process_image(images[radius], frame_sequence=seq, timestamp_ms=timestamp)
            expected = []
            for i, (oracle, record) in enumerate(zip(original, (LipWireV1(), LipWire()))):
                record.frame, record.time = seq, timestamp
                record.weights[:] = oracle.step(raw[radius])
                expected.append(record)
                active[i].append(struct.unpack_from('<i', oracle.state(), 0x114)[0] > 25)
            frames.append((expected, actual))
        for flags in active:
            if 'loss' in phase and any(flags):
                raise AssertionError(f'Expression gate remained active during {phase}')
            if 'loss' not in phase and (flags[0] or not flags[-1]):
                raise AssertionError(f'Expression gate did not open during {phase}')
        gated.append(dict(phase=phase, first_sequence=start, frames=length,
                          presence=float(raw[radius][0]), input_sha256=hashlib.sha256(images[radius]).hexdigest(),
                          first_active_sequence=[start+flags.index(True) if any(flags) else None for flags in active]))
    return frames, gated


def record_bytes(record):
    return struct.pack('<ii', record.frame, record.time) + bytes(record.weights)


def linux_reads(sdk, frames, directory):
    library = C.CDLL(str(sdk.resolve()))
    getters = [(1, library.GetLipData, LipDataV1), (3, library.GetLipData_v2, LipDataV2)]
    stream = bytearray()
    with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(directory)):
        try:
            for index, (_, actual) in enumerate(frames):
                for record in actual:
                    publish(record, directory)
                for (kind, getter, typ), source in zip(getters, actual, strict=True):
                    if index == 0 and library.Initial(kind, None) != 0:
                        raise RuntimeError(f'Native SDK could not initialize lip type {kind}')
                    result = typ()
                    if getter(C.byref(result)) != 0 or record_bytes(result) != record_bytes(source):
                        raise AssertionError(f'Linux SDK lip type {kind} disagrees with producer at frame {index+1}')
                    stream.extend(record_bytes(result))
        finally:
            for kind, _, _ in reversed(getters):
                library.Release(kind)
    return stream


def windows_reads(sdk, frames, root):
    hashes, env = build_probe(sdk, root)
    directory = root/'frames'
    host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), module_types=(9, 10, 15))
    read_index = 0
    original_handle = ContextRequests.handle

    def serve(context, packet):
        nonlocal read_index
        header = RuntimeRequestHeader.decode(packet[:14])
        if header.command == 17 and host._module_registry.kind_for_handle(header.field0) == 10:
            expected, _ = frames[read_index]
            for record in expected:
                publish(record, directory)
            read_index += 1
        return original_handle(context, packet)

    try:
        for port in range(8100, 9999, 2):
            try:
                master, alive = host.start(port, port + 1)
                break
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
        else:
            raise RuntimeError('No available four-digit port pair for the Windows SDK')
        with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(directory)), patch.object(ContextRequests, 'handle', serve):
            for record in frames[0][0]:
                publish(record, directory)
            completed = subprocess.run([root/'sr_runtime.exe', str(master), str(alive), '--lip-reacquisition'],
                                       input=f'{len(frames)}\n', cwd=root, env=env, text=True,
                                       capture_output=True, timeout=100)
            if completed.returncode:
                raise RuntimeError(f'Windows SDK probe exited {completed.returncode}: {completed.stdout} {completed.stderr}')
        result = (root/'lip-getters.bin').read_bytes()
        if read_index != len(frames) or result != b''.join(record_bytes(r) for expected, _ in frames for r in expected):
            raise AssertionError('Windows SDK getter metadata or weights differ from the original kernel stream')
        return result, hashes['SRanipal']
    finally:
        host.close()
        subprocess.run(['wineserver', '-k'], env=env, timeout=15, check=False)
        subprocess.run(['wineserver', '-w'], env=env, timeout=15, check=True)


def compare(linux, windows):
    layout = np.dtype([('v1_meta', '<i4', 2), ('v1', '<f4', 27), ('v2_meta', '<i4', 2), ('v2', '<f4', 60)])
    actual, expected = (np.frombuffer(blob, layout) for blob in (linux, windows))
    errors = {}
    for version in ('v1', 'v2'):
        np.testing.assert_array_equal(actual[version+'_meta'], expected[version+'_meta'])
        np.testing.assert_allclose(actual[version], expected[version], rtol=1e-4, atol=1e-4)
        errors[version] = float(np.max(np.abs(actual[version] - expected[version])))
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, required=True, help='Extracted MSI runtime directory')
    parser.add_argument('--windows-sdk', type=Path, action='append', required=True, help='Directory containing SRanipal.dll and its dependencies')
    parser.add_argument('--linux-sdk', type=Path, default=ROOT/'build/native/libSRanipal.so')
    parser.add_argument('--assets', type=Path, default=asset_root())
    args = parser.parse_args()
    # The existing Unicorn oracle holds dynamic ctypes register types for the whole replay.
    gc.disable()
    with patch.dict(os.environ, SRANIPAL_LINUX_INFERENCE='python', SRANIPAL_LINUX_LIP_NUMERICS='python'):
        frames, phases = predictions(args.runtime, args.assets)
    trials = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        linux = linux_reads(args.linux_sdk, frames, root/'linux-frames')
        for idx, sdk in enumerate(args.windows_sdk):
            directory = root/f'windows-{idx}'
            directory.mkdir()
            windows, sdk_hash = windows_reads(sdk, frames, directory)
            trials.append(dict(windows_sdk_sha256=sdk_hash, returned_frame_pairs=len(frames),
                               weights_compared=len(frames)*87, reference_records_sha256=hashlib.sha256(windows).hexdigest(),
                               maximum_absolute_error=compare(linux, windows)))
    report = dict(phases=phases, comparisons=trials, linux_sdk_sha256=hashlib.sha256(args.linux_sdk.read_bytes()).hexdigest(),
                  linux_records_sha256=hashlib.sha256(linux).hexdigest(),
                  scope='Generated packed 800x400 images, source-derived preprocessing, shipped model kernels on CPU and isolated original postprocessor instructions. Windows DLLs read the reference stream under Wine through the Linux host. The rebuilt Linux SDK reads independent Linux inference. No physical camera or Windows GPU runtime.')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
