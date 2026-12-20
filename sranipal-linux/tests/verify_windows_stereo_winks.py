"""Compare sampled SDK fields and callback delivery during model-derived, held eyelid poses.

Run privately with the two original SDK directories, as for verify_windows_fixation_excursions.py.
"""
import argparse
import ctypes as C
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import tempfile
import time
from unittest.mock import patch

from sranipal_linux.frames import EyeDataV2, EYE_IMAGE_END, EYE_LEGACY_VALUES_END, EYE_VERBOSE_END, publish
from test_rust_eye_replay import gaze, image, reference
from verify_windows_fixation_excursions import DEFAULT_HOST, SDK, ask, build_probe, receive, seeded, sha, standalone_host, stop_client
from verify_windows_standalone_usb_stereo import PublicSample, projections
from enrolled_sdk import ENROLLED_CONFIG

POSES = (('warmup', (75,130)), ('bilateral_half', (75,130)), ('open', (45,245)),
         ('left_wink', (165,65)), ('reopen_left', (45,245)), ('right_wink', (45,5)), ('reopen_right', (45,245)))


def inputs():
    def packets():
        for i in range(len(POSES)*64):
            phase, step = divmod(i, 64)
            if step == 0:
                for side, level in enumerate(POSES[phase][1]):
                    yield image(side, i + 2, phase + 1, level=level)
            yield gaze(i+2, i*12000, x_fixed=256*(i%100-50))
    frames = reference(packets(), 'htc-buffer')
    samples = []
    for phase, (name, levels) in enumerate(POSES[1:], 1):
        for index in range(6, 61):
            seq = 2 + phase*64 + index
            frame, aux = frames[seq]
            item = EyeDataV2.from_buffer_copy(frame)
            lids = [item.verbose.left.openness, item.verbose.right.openness]
            classes = ['closed' if n <= .3 else 'open' if n >= .7 else 'half' for n in lids]
            wanted = {'bilateral_half':['half','half'], 'left_wink':['closed','open'], 'right_wink':['open','closed']}
            if classes != wanted.get(name, ['open','open']):
                raise AssertionError(f'Unexpected model response in {name}: {lids}')
            if index in (6, 33, 60):
                samples.append((name, levels, item, aux))
    return samples


def compare_public(actual, expected, field, candidates):
    matches = {kind for kind, body in expected[field].items() if bytes(actual) == body}
    candidates.intersection_update(matches)
    if not candidates:
        raise AssertionError(f'{field} sequence {actual.frame_sequence} differs from both stable projection modes')


def poll_callback(read, sequence):
    deadline = time.monotonic() + .4
    while True:
        result = read()
        if result is not None and result.frame_sequence == sequence:
            return result
        if time.monotonic() >= deadline:
            raise TimeoutError(f'Callback did not deliver held sample {sequence}')
        time.sleep(.003)


def compare_callback(actual, expected, previous, candidates):
    # Camera and prediction arrive through independent subscriptions. Camera
    # arrival can use the last published prediction while the new one is in flight.
    inherited = EyeDataV2.from_buffer_copy(expected['callback']['camera'])
    inherited.no_user = previous.no_user
    for side in ('left','right'):
        getattr(inherited.verbose, side).openness = getattr(previous.verbose, side).openness
        setattr(inherited, side+'_expression', getattr(previous, side+'_expression'))
    matches = set()
    if bytes(actual) == expected['callback']['camera']:
        matches.add('camera')
    if bytes(actual) in (expected['callback']['predicted'], bytes(inherited)):
        matches.add('latest_available_prediction')
    candidates.intersection_update(matches)
    if not candidates:
        raise AssertionError(f'Callback at {actual.frame_sequence} differs from camera and both available predictions')


def native(root, library, host, samples):
    frames, reader = root/'frames', root/'reader'
    reader.mkdir()
    sdk = C.CDLL(str(library))
    most_recent = []
    @C.CFUNCTYPE(None, C.POINTER(EyeDataV2))
    def callback(pointer):
        most_recent[:] = [EyeDataV2.from_buffer_copy(pointer.contents)]
    with ExitStack() as stack:
        _, ports = stack.enter_context(standalone_host(frames, executable=host))
        stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(reader),
                            SRANIPAL_LINUX_MASTER_PORT=str(ports[0]), SRANIPAL_LINUX_HID_NODE='frame',
                            SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG)))
        with seeded(frames):
            if sdk.Initial(2,None) != 0:
                raise RuntimeError('Linux SDK Eye v2 initialization failed')
            stack.callback(sdk.Release, 2)
            if sdk.RegisterEyeDataCallback_v2(callback) != 0:
                raise RuntimeError('Linux callback registration failed')
            stack.callback(sdk.UnregisterEyeDataCallback_v2, callback)
        modes = {'v2': {'predicted','camera'}, 'callback': {'latest_available_prediction','camera'}}
        previous = EyeDataV2()
        hashes = set()
        for _, _, frame, aux in samples:
            publish(frame, frames, eye_aux=aux)
            output = EyeDataV2()
            if sdk.GetEyeData_v2(C.byref(output)):
                raise RuntimeError('Linux public eye getter failed')
            expected = projections(frame, aux)
            compare_public(output, expected, 'v2', modes['v2'])
            cb = poll_callback(lambda: most_recent[-1] if most_recent else None, frame.frame_sequence)
            compare_callback(cb, expected, previous, modes['callback'])
            previous = frame
            pixels = (C.c_ubyte * 20000)()
            has_image, has_expression = C.c_int32(), C.c_int32()
            if sdk.SRanipalLinux_GetEyeFrameCapabilities(C.byref(output), pixels, len(pixels),
                      C.byref(has_image), C.byref(has_expression)) or (has_image.value, has_expression.value) != (1,1):
                raise RuntimeError('Linux camera/predictor capability read failed')
            if bytes(pixels) != aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END] or bytes(output) != bytes(frame):
                raise AssertionError('Linux predicted frame or stereo pixels differ')
            hashes.add(hashlib.sha256(bytes(pixels)).hexdigest())
    return {k: sorted(v) for k,v in modes.items()}, sorted(hashes)


def windows(root, sdk, host, samples):
    hashes, env = build_probe(sdk, root)
    modes = {'v2': {'predicted','camera'}, 'callback': {'latest_available_prediction','camera'}}
    pictures = set()
    with ExitStack() as wine:
        wine.callback(subprocess.run, ['wineserver','-w'], env=env, timeout=15, check=True)
        wine.callback(subprocess.run, ['wineserver','-k'], env=env, timeout=15, check=False)
        subprocess.run(['wineboot','-i'], env=env, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=90, check=True)
        for mode in ('public', 'modules'):
            frames = root / mode
            with ExitStack() as stack:
                _, ports = stack.enter_context(standalone_host(frames, executable=host, master_port=8100, alive_port=8101))
                with seeded(frames):
                    peer = subprocess.Popen([root/'sr_runtime.exe', *map(str, ports), '--stereo-'+mode], cwd=root,
                                env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                    stack.callback(stop_client, peer)
                    if receive(peer) != 'ready':
                        raise RuntimeError(f'Windows {mode} did not start')
                    peer.stdin.write('initialize\n')
                    peer.stdin.flush()
                    if not select.select([peer.stdout], [], [], 45)[0]:
                        raise TimeoutError(f'Windows {mode} SDK initialization timed out')
                    if receive(peer) != ([1035,0,0] if mode=='public' else 0):
                        raise RuntimeError(f'Windows {mode} initialization failed')
                previous = EyeDataV2()
                for _, _, frame, aux in samples:
                    publish(frame, frames, eye_aux=aux)
                    def read():
                        status = ask(peer, 'read')
                        if status != ([-2,0,-2] if mode=='public' else [0,0,0]):
                            raise RuntimeError(f'Windows {mode} read returned {status}')
                        return (root/'stereo-read.bin').read_bytes()
                    if mode == 'public':
                        sample = PublicSample.from_buffer_copy(read())
                        expect = projections(frame, aux)
                        compare_public(sample.v2, expect, 'v2', modes['v2'])
                        cb = poll_callback(lambda: PublicSample.from_buffer_copy(read()).callback, frame.frame_sequence)
                        compare_callback(cb, expect, previous, modes['callback'])
                        previous = frame
                    else:
                        meta = struct.pack('<ii', frame.frame_sequence, frame.timestamp)
                        pixels = aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END]
                        expected = (pixels + meta + aux[:EYE_VERBOSE_END] + aux[EYE_VERBOSE_END:EYE_LEGACY_VALUES_END]
                                    + pixels + meta + aux[EYE_IMAGE_END:] + pixels + meta)
                        if read() != expected:
                            raise AssertionError(f'Original component measurements, predictors or stereo pixels differ at {frame.frame_sequence}')
                        pictures.add(hashlib.sha256(pixels).hexdigest())
                if ask(peer,'release') != ([1035,0,0] if mode=='public' else 0) or peer.wait(timeout=8):
                    raise RuntimeError(f'Failed to release original {mode} client')
    return dict(sdk_sha256=hashes['SRanipal'], transport_sha256=hashes['ViveSR_Client'],
                public_projection={k: sorted(v) for k,v in modes.items()}, stereo_hashes=sorted(pictures))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('windows_sdks',nargs=2,type=Path)
    args=parser.parse_args()
    samples=inputs()
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)
        modes,pixels=native(root,SDK,DEFAULT_HOST,samples)
        originals=[]
        for i,directory in enumerate(args.windows_sdks):
            build=root/str(i);build.mkdir()
            data=windows(build,directory.resolve(),DEFAULT_HOST,samples)
            if data.pop('stereo_hashes')!=pixels:
                raise AssertionError('Windows component pixels differ from the native SDK preview')
            originals.append(data)
    if len({v['sdk_sha256'] for v in originals})!=2:
        raise ValueError('Two distinct original SDKs are required')
    poses={}
    for name,levels,frame,aux in samples:
        row=poses.setdefault(name,dict(stereo_levels=levels,observations=[]))
        row['observations'].append(dict(sequence=frame.frame_sequence,sdk_timestamp_ms=frame.timestamp,
            inferred_left=frame.verbose.left.openness,inferred_right=frame.verbose.right.openness))
    print(json.dumps(dict(scope='448 synthetic wearable events and seven stereo pairs processed with the eye model weights. '
        '18 held publications through independent native and original Windows SDK clients under Wine. No headset HID present in Wine.',
        linux_sdk_sha256=sha(SDK),host_sha256=sha(DEFAULT_HOST),linux_public_projection=modes,original_windows_clients=originals,
        comparison='Full 240-byte public polling/callback structures checked per sample against camera or predictor projection; '
        'asynchronous callbacks may carry the last delivered predictor. '
        'Original component API returned exact legacy/modern predictions, raw measurements, metadata and stereo pixels.',
        inference_samples_per_pose_checked=55, observed_sdk_frames_per_pose=3, pose_source_time_span_ms=648,
        distinct_verified_stereo_sha256=pixels, measured_wearable_openness=[.5,.5],poses=poses),indent=2))


if __name__=='__main__':
    main()
