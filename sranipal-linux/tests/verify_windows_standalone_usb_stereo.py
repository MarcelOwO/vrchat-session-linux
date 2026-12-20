"""Read native USB eye frames through two original Windows clients in private Wine profiles."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import time
import tempfile
import unittest

import numpy as np
from unittest.mock import patch

from sranipal_linux.frames import EyeData, EyeDataV2, Verbose, EYE_VERBOSE_END, EYE_IMAGE_END, EYE_LEGACY_VALUES_END
from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_acquisition import acquired_eye_frames, fixture_binary
from test_rust_eye_replay import ASSETS, compare_payload, image, reference
from test_standalone_sdk_clients import DEFAULT_HOST, ask, receive, standalone_host, stop_client
from test_standalone_usb_stereo import FIXTURE, STEREO_LEVELS, tracker_gaze, fresh_predictor_reference
from verify_windows_standalone_eye_parameters import build_probe


def digest(data):
    return hashlib.sha256(data).hexdigest()


class PublicSample(C.Structure):
    _fields_ = [('v1',EyeData), ('v2',EyeDataV2), ('with_image',EyeData), ('callback',EyeDataV2),
                ('legacy',C.c_float*6), ('pixels',C.c_uint8*20000)]


WARMUP = 640

def setup(root, *, module_trial):
    (root/'serve-controls-while-held').touch()
    (root/'scenario').write_text('accepted')
    (root/'assets-path').write_text(str(ASSETS))
    # Hold the wearable lids open while changing each actual stereo image pose.
    samples = [(i+2, (max(0,i-WARMUP)-72)*512) for i in range(WARMUP+144)]
    records = []
    for i,(seq,fixed) in enumerate(samples):
        if i==0 or (i>=WARMUP and (i-WARMUP)%48==0):
            for side,level in enumerate(STEREO_LEVELS[max(0,i-WARMUP)//48]):
                packet = image(side,seq,max(0,i-WARMUP)//48+1,level=level)
                (root/f'{i}-{side}.image').write_bytes(packet[0].encode())
                records.append(packet)
        records.append(tracker_gaze(seq,0,x_fixed=fixed))
    with patch.dict(os.environ, SRANIPAL_LINUX_WIRE='python', SRANIPAL_LINUX_INFERENCE='python',
                    SRANIPAL_LINUX_EYE_NUMERICS='python'):
        hosted = fresh_predictor_reference(records,WARMUP+1) if module_trial else None
        return samples, reference(records,'htc-buffer'), hosted


def projections(frame, aux):
    measured = Verbose.from_buffer_copy(aux)
    raw1, raw2, with_image = EyeData(), EyeDataV2(), EyeData()
    for f in (raw1,raw2,with_image):
        f.frame_sequence, f.timestamp, f.verbose = frame.frame_sequence, frame.timestamp, measured
    values = struct.unpack_from('<6f', aux, EYE_VERBOSE_END)
    with_image.no_user = values[0]>0
    predicted1 = EyeData.from_buffer_copy(with_image)
    predicted1.verbose.left.openness, predicted1.verbose.right.openness = values[2:4]
    callback_camera = EyeDataV2.from_buffer_copy(raw2)
    callback_camera.no_user = (measured.left.validity | measured.right.validity) & 1
    return {'callback': {'camera': bytes(callback_camera), 'predicted': bytes(frame)}, 'v1': {'camera': bytes(raw1), 'predicted': bytes(predicted1)},
            'v2': {'camera': bytes(raw2), 'predicted': bytes(frame)},
            'with_image': bytes(with_image)}


def run_mode(root, env, mode):
    check = unittest.TestCase()
    work = root / mode
    work.mkdir(mode=0o700)
    samples, expected, hosted = setup(work,module_trial=mode=='modules')
    frames = work/'frames'
    first = samples[0][0]
    selected = {first+WARMUP+i for i in (2,30,46,50,70,94,98,143)}
    history = {}
    modes = {key: {'camera','predicted'} for key in ('v1','v2','callback')}
    callback_seqs, hashes = set(), set()
    pub_status, init, release = None, None, None
    model_error = 0.
    sdk_model_error = 0.
    cold_module_read = None
    gaze, lids, count = [], [[],[]], 0
    with ExitStack() as stack:
        _, ports = stack.enter_context(standalone_host(frames,master_port=8100,alive_port=8101))
        warmup = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        with acquired_eye_frames(work,samples,fixture=FIXTURE,source=tracker_gaze) as seqs:
            for seq in seqs:
                live = read_live_frame('eye',directory=frames,include_auxiliary=True)
                check.assertIsNotNone(live)
                check.assertEqual(live.data.frame_sequence,seq)
                oracle, aux_ref = expected[seq]
                ref = EyeDataV2.from_buffer_copy(oracle)
                ref.timestamp = live.data.timestamp
                model_error = max(model_error,compare_payload(check,bytes(live.data)+live.auxiliary,bytes(ref),aux_ref))
                aux = live.auxiliary
                projected = projections(live.data,aux)
                history[seq] = projected['callback']
                if seq==first:
                    proc = subprocess.Popen([root/'sr_runtime.exe',*map(str,ports),'--stereo-'+mode],cwd=root,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True)
                    stack.callback(stop_client,proc)
                    def initialize():
                        try:
                            check.assertEqual(receive(proc),'ready')
                        except RuntimeError as exc:
                            raise AssertionError(f'{mode} context, code {proc.wait(timeout=5)}') from exc
                        if mode=='modules':
                            return 'ready'
                        proc.stdin.write('initialize\n')
                        proc.stdin.flush()
                        if not select.select([proc.stdout], [], [], 40)[0]:
                            raise TimeoutError('Windows SDK stereo initialization timed out')
                        return receive(proc)
                    opening = warmup.submit(initialize)
                if seq < first + WARMUP:
                    if opening.done():
                        init = opening.result()
                    else:
                        time.sleep(.07)
                    continue
                if init is None:
                    init = opening.result(timeout=3)
                if mode=='public':
                    check.assertEqual(init, [1035,0,0])
                elif seq==first+WARMUP:
                    # The ordinary SDK client creates, starts and links its two
                    # predictors while this camera publication is held.
                    check.assertEqual(init,'ready')
                    init = ask(proc,'initialize')
                    check.assertEqual(init,0)
                    cold_module_read = ask(proc,'read')
                    check.assertEqual(cold_module_read,[13,13,13])
                if seq not in selected:
                    continue
                status = ask(proc,'read')
                buf = (root/'stereo-read.bin').read_bytes()
                raw = aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END]
                if mode=='public':
                    sample = PublicSample.from_buffer_copy(buf)
                    check.assertEqual(len(buf),C.sizeof(PublicSample))
                    if pub_status is None:
                        pub_status=status
                    check.assertEqual(status,pub_status)
                    check.assertEqual(status[1],0)
                    for i,kind in enumerate(('v1','v2')):
                        if status[i]==0:
                            frame = getattr(sample,kind)
                            check.assertEqual(frame.frame_sequence,seq)
                            modes[kind] &= {k for k,v in projected[kind].items() if v==bytes(frame)}
                            check.assertTrue(modes[kind], f'{kind} differs from camera or predictor, seq {seq}')
                    if status[2]==0:
                        check.assertEqual(bytes(sample.with_image),projected['with_image'])
                        check.assertEqual(bytes(sample.pixels),raw)
                        check.assertEqual(bytes(sample.legacy),aux[EYE_VERBOSE_END:EYE_LEGACY_VALUES_END])
                        hashes.add(digest(bytes(sample.pixels)))
                    if sample.callback.frame_sequence in history:
                        cb = sample.callback.frame_sequence
                        modes['callback'] &= {k for k,v in history[cb].items() if v==bytes(sample.callback)}
                        check.assertTrue(modes['callback'],f'callback differs from both original module projections, seq {cb}')
                        callback_seqs.add(cb)
                    gaze.append(sample.v2.verbose.left.direction.x)
                else:
                    check.assertEqual(status,[0,0,0])
                    meta = struct.pack('<ii',seq,live.data.timestamp)
                    predicted_aux = hosted[seq][1]
                    check.assertEqual(buf[:20208],raw+meta+aux[:EYE_VERBOSE_END])
                    check.assertEqual(len(buf),20208+20032+20128)
                    for start,width,offset in ((20208,6,EYE_VERBOSE_END),(20208+20032,30,EYE_IMAGE_END)):
                        got = struct.unpack_from(f'<{width}f',buf,start)
                        wanted = struct.unpack_from(f'<{width}f',predicted_aux,offset)
                        np.testing.assert_allclose(got,wanted,rtol=2e-5,atol=2e-5)
                        sdk_model_error = max(sdk_model_error,max(abs(a-b) for a,b in zip(got,wanted)))
                        image_start = start+width*4
                        check.assertEqual(buf[image_start:image_start+20008],raw+meta)
                    hashes.add(digest(buf[:20000]))
                    gaze.append(Verbose.from_buffer_copy(buf[20008:20208]).left.direction.x)
                    values = struct.unpack_from('<30f',buf,20208+20032)
                    for side in range(2):
                        lids[side].append(values[side+2])
                count+=1
            release = ask(proc,'release')
            check.assertEqual(release,init if mode=='public' else 0)
        check.assertEqual(proc.wait(timeout=8),0)
    device = json.loads((work/'result.json').read_text())
    check.assertEqual(count,len(selected))
    check.assertEqual(device['image_subscription'],{'state':'active'})
    check.assertTrue(device['shutdown_acknowledged'])
    check.assertGreater(max(gaze)-min(gaze),.5)
    if mode=='modules':
        check.assertEqual(len(hashes),3)
        for eye in lids:
            check.assertTrue(any(.05<x<.95 for x in eye))
        check.assertTrue(any(l-r>.01 for l,r in zip(*lids)),lids)
        check.assertTrue(any(r-l>.01 for l,r in zip(*lids)),lids)
    else:
        check.assertGreaterEqual(len(callback_seqs),3)
    if mode=='public':
        init = dict(zip(('Initial(0)','Initial(2)','RegisterEyeDataCallback_v2'),init))
        release = {'Release(0)': None if init['Initial(0)'] else release[0],
                   'Release(2)': release[1], 'UnregisterEyeDataCallback_v2': release[2]}
    return dict(frames_compared_with_python=len(history), sdk_frames_read=count, initialization=init,
                public_getter_statuses=(dict(zip(('GetEyeData','GetEyeData_v2','GetEyeDataAndImage'),pub_status))
                                        if mode=='public' else None),
                public_frame_sources=({k:sorted(v) if k=='callback' or not pub_status[i] else None
                                       for i,(k,v) in enumerate(modes.items())} if mode=='public' else None),
                callback_sequences=sorted(callback_seqs), release=release, preview_sha256=sorted(hashes),
                gaze_span=max(gaze)-min(gaze), predicted_openness_by_eye=lids if mode=='modules' else None,
                cold_module_statuses=cold_module_read,
                max_sdk_python_model_absolute_error=sdk_model_error if mode=='modules' else None,
                max_python_model_absolute_error=model_error, shutdown_acknowledged=device['shutdown_acknowledged'])


def verify(sdk):
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)
        hashes, env=build_probe(sdk,root)
        # A headless, fresh profile permits the legacy initialization to return its actual agreement status.
        for variable in ('DISPLAY','WAYLAND_DISPLAY'):
            env.pop(variable,None)
        try:
            subprocess.run(['wineboot','-i'],env=env,cwd=root,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,timeout=90,check=True)
            return dict(sdk=hashes['SRanipal'],client=hashes['ViveSR_Client'],
                        trials={mode:run_mode(root,env,mode) for mode in ('public','modules')})
        finally:
            subprocess.run(['wineserver','-k'],env=env,timeout=15,check=False)
            subprocess.run(['wineserver','-w'],env=env,timeout=15,check=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sdk_directories',nargs='+',type=Path)
    paths=parser.parse_args().sdk_directories
    print(json.dumps(dict(scope='Original Windows SDK/transport clients of native Rust USB stereo acquisition and SDK host in Wine, synthetic usbfs kernel',
                          hardware_tested=False,sha256={p.name:digest(p.read_bytes()) for p in (DEFAULT_HOST,fixture_binary())},
                          builds=[verify(p.resolve()) for p in paths]),indent=2))
