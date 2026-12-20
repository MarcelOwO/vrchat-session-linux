"""Compare original ViveSR module polling and callbacks on identical, stepped camera frames."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time
import unittest

import numpy as np

from sranipal_linux.frames import EYE_IMAGE_END, EYE_LEGACY_VALUES_END, EYE_VERBOSE_END
from sranipal_linux.readout import RecordedEyeInput
from sranipal_linux.tobii_link import UsbServiceMessage
from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_acquisition import acquired_eye_frames, fixture_binary
from test_rust_eye_replay import ASSETS, image
from test_standalone_sdk_clients import DEFAULT_HOST, ask, receive, standalone_host, stop_client
from test_standalone_usb_stereo import FIXTURE, STEREO_LEVELS
from verify_windows_standalone_eye_parameters import build_probe
from verify_windows_standalone_predictor_bypass import SOURCE, python_source
from windows_eye_camera_reference import (CAMERA_SCHEDULE, camera_input, camera_witnesses,
                                          decode_camera, verify_camera)

WARMUP = 200
STEPS = 100
# Commands execute while the frame at the given step is held. A real Start can
# publish the older of the two queued inputs even before another measurement.
SCHEDULE = {
    0: ('create 11','init 11','start 11','create 12','init 12','link 12','start 12'),
    2: ('watch 12',),
    8: ('create 14','init 14','link 14'),
    22: ('start 14','watch 14'),
    28: ('unwatch 12','stop 12'),
    38: ('start 12','watch 12'),
    41: ('unlink 14',),
    48: ('link 14',),
    53: ('stop 11',),
    59: ('start 11',),
    65: ('unwatch 14','stop 14','release 14'),
    67: ('init 14',),
    70: ('start 14','watch 14'),
    81: ('unwatch 14','stop 14','release 14','destroy 14'),
    83: ('create 14','init 14','start 14'),
    86: ('link 14',),
    88: ('watch 14',),
    98: ('unwatch 14','unwatch 12'),
}


def sources(root, source=SOURCE, *, wearable=False):
    (root/'scenario').write_text('missing' if wearable else 'accepted')
    (root/'assets-path').write_text(str(ASSETS))
    (root/'serve-controls-while-held').touch()
    samples,grouped = [],[]
    for i in range(WARMUP+STEPS):
        seq = i+2
        fixed = (seq%129-64)*512
        samples.append((seq,fixed))
        packets = []
        if not wearable and (i==0 or i>=WARMUP):
            phase = max(0,i-WARMUP)
            levels = STEREO_LEVELS[(phase//4)%3]
            for side,base in enumerate(levels):
                # Distinct pixels also distinguish two adjacent queued source frames.
                packet = image(side,seq,phase+1,level=base+(phase%4)-1)
                (root/f'{i}-{side}.image').write_bytes(packet[0].encode())
                packets.append(packet)
        packets.append(source(seq,0,x_fixed=fixed))
        grouped.append(packets)
    return samples,grouped


def decode(buf, kind, inputs):
    if kind==11:
        return decode_camera(buf,inputs)
    floats = 6 if kind==12 else 30
    start = 4*floats
    values = struct.unpack_from(f'<{floats}f',buf)
    pixel_hash = hashlib.sha256(buf[start:start+20000]).hexdigest()
    seq,stamp = struct.unpack_from('<ii',buf,start+20000)
    if len(buf)!=start+20008 or seq not in inputs or inputs[seq][:2]!=(stamp,pixel_hash):
        raise AssertionError(f'Predictor {kind} mismatched image, timestamp or sequence {seq}: {stamp}/{pixel_hash}')
    return dict(sequence=seq, pixels=pixel_hash, values=values)


def observe(proc, root, kind, inputs, subscribed, wearable=False, *, new_registration_after_stop=False):
    check = unittest.TestCase()
    op='metadata' if wearable else 'poll'
    code = ask(proc,f'{op} {kind}')
    result = dict(status=code)
    path = root/'stereo-read.bin'
    if code==0:
        result['poll'] = decode(path.read_bytes(),kind,inputs)
    if wearable:
        # Field 0 has a fixed 20000-byte contract. A wearable-only camera
        # publishes metadata without providing a synthetic image for this call.
        with_image=ask(proc,f'poll {kind}')
        check.assertEqual(with_image,13 if code==0 else code)
        result['with_image_status']=with_image
    if subscribed:
        wanted = result['poll']['sequence'] if code==0 else -1
        count,ack = ask(proc,f'callback {kind} {wanted}')
        if new_registration_after_stop:
            check.assertGreaterEqual(wanted,0)
            check.assertEqual(count,0,'New callback received a retired publication after stationary Start')
            result['callback_count']=0
            return result
        if wanted>=0 and (not count or ack!=wanted):
            raise AssertionError(f'Predictor {kind} callback {ack} (count {count}) did not reach {wanted}')
        result['callback_count'] = count
        if count:
            cb = decode(path.read_bytes(),kind,inputs)
            if wanted>=0:
                check.assertEqual(cb,result['poll'])
            result['callback'] = cb
    return result


def trial(sdk, host, *, camera=False, gaze_ticks=None, wearable=False):
    check = unittest.TestCase()
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        hashes, env = build_probe(sdk, root)
        for var in ('DISPLAY','WAYLAND_DISPLAY'):
            env.pop(var,None)
        stack.callback(subprocess.run,['wineserver','-w'],env=env,timeout=15,check=True)
        stack.callback(subprocess.run,['wineserver','-k'],env=env,timeout=15,check=False)
        subprocess.run(['wineboot','-i'],env=env,cwd=root,stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=90,check=True)
        source = camera_input if camera else SOURCE
        schedule = CAMERA_SCHEDULE if camera else SCHEDULE
        if wearable:
            schedule={step:tuple(op for op in actions if op=='quiet' or
                      (op.split()[1]=='11' and op.split()[0] not in ('watch','unwatch')))
                      for step,actions in schedule.items()}
        samples,grouped = sources(root,source,wearable=wearable)
        if camera:
            (root/'record-camera-clock').touch()
            if host is None and gaze_ticks is None:
                gaze_ticks={seq:seq*9_000_000 for seq,_ in samples}
        ticks = {}
        decoder = RecordedEyeInput(0,False)
        frames = root/'frames'
        if host is None:
            ports,seqs,engine = stack.enter_context(python_source(frames,grouped,samples,gaze_ticks=gaze_ticks,wearable=wearable))
        else:
            _,ports = stack.enter_context(standalone_host(frames,executable=host,master_port=8100,alive_port=8101))
            producer_scope=stack.enter_context(ExitStack())
            seqs=producer_scope.enter_context(acquired_eye_frames(root,samples,fixture=FIXTURE,source=source))
            engine = None
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        known, subscribed, inputs, observations = set(),set(),{},[]
        for i,seq in enumerate(seqs):
            step = i-WARMUP
            live = read_live_frame('eye',directory=frames,include_auxiliary=True)
            check.assertEqual(live.data.frame_sequence,seq)
            pixels = live.auxiliary[EYE_LEGACY_VALUES_END:EYE_IMAGE_END]
            raw = live.auxiliary[:EYE_VERBOSE_END]
            if camera:
                # Registered SDK camera settings never modify the independent continuous source.
                unfiltered=decoder.decode_timed_htc_sample(UsbServiceMessage(0,grouped[i][-1][0])).verbose
                check.assertEqual(raw,bytes(unfiltered),f'Continuous gaze changed at {seq}')
                ticks[seq]=live.published_monotonic_ns
            inputs[seq] = (live.data.timestamp,hashlib.sha256(pixels).hexdigest(),raw)
            if i==0:
                proc = subprocess.Popen([root/'sr_runtime.exe',*map(str,ports),'--stereo-scheduling'],cwd=root,
                                        env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
                stack.callback(stop_client,proc)
                process_ready = pool.submit(receive,proc)
            if step<0:
                if not process_ready.done():
                    time.sleep(.05)
                continue
            check.assertEqual(process_ready.result(timeout=1),'ready')
            for action in schedule.get(step,()):
                if action=='quiet':
                    before={k:observe(proc,root,k,inputs,k in subscribed,wearable) for k in known}
                    time.sleep(.65)
                    after={k:observe(proc,root,k,inputs,k in subscribed,wearable) for k in known}
                    check.assertEqual(before,after,f'Healthy source-quiet read changed at step {step}')
                    continue
                op,kind = action.split()[:2]
                if camera and op=='stop' and int(kind) in subscribed:
                    # Drain the callback for this source before Stop invalidates its future queue.
                    observe(proc,root,int(kind),inputs,True,wearable)
                check.assertEqual(ask(proc,action),0,f'step {step}: {action}')
                kind = int(kind)
                if op=='create' and (camera or kind!=11):
                    known.add(kind)
                elif op=='destroy':
                    known.remove(kind)
                elif op=='watch':
                    subscribed.add(kind)
                elif op=='unwatch':
                    subscribed.remove(kind)
            row = {}
            for kind in sorted(known):
                try:
                    value = observe(proc,root,kind,inputs,kind in subscribed,wearable,
                                    new_registration_after_stop=camera and step==77 and kind==11)
                except AssertionError as exc:
                    raise AssertionError(f'Step {step}, source {seq}, predictor {kind}: {exc}') from exc
                if engine is not None and value['status']==0:
                    py = engine.read(kind)
                    check.assertIsNotNone(py)
                    check.assertEqual(value['poll'],decode(b''.join(py.fields),kind,inputs))
                row[kind] = value
            observations.append(row)
            if i==len(samples)-1 and camera and host is not None:
                # Preserve the original inodes and xattrs. Only after the native
                # generation releases its locks do we republish those in this
                # private directory to test stale-writer rejection.
                retired = []
                for name in ('eye.frame','eye-modules.frame','eye-parameters.sock'):
                    path=frames/name
                    if path.exists():
                        old=root/('retired-'+name)
                        os.link(path,old)
                        retired.append((old,path))
            elif i==len(samples)-1:
                check.assertEqual(ask(proc,'end 0'),0)
                check.assertEqual(proc.wait(timeout=4),0)
        if camera:
            if host is not None:
                producer_scope.close()  # Wait for the child process, then restore its old inodes.
                check.assertTrue(json.loads((root/'result.json').read_text())['shutdown_acknowledged'])
                for old,path in retired:
                    check.assertFalse(path.exists(),path.name)
                    old.rename(path)
                read='metadata' if wearable else 'poll'
                stale={k:ask(proc,f'{read} {k}') for k in sorted(known)}
                check.assertEqual(stale,{k:13 for k in known},'Old inodes are readable after clean source exit')
                check.assertEqual(ask(proc,'end 0'),0)
                check.assertEqual(proc.wait(timeout=4),0)
            return hashes,observations,ticks
        for kind,start,end in ((14,42,48),(12,54,59),(14,54,59)):
            # No new publication while the camera is stopped or the link is absent.
            check.assertEqual(observations[end][kind]['callback_count'],
                              observations[start][kind]['callback_count'],(kind,start,end))
        return hashes,observations


def verify(sdk,host):
    hashes,python = trial(sdk,None)
    _,rust = trial(sdk,host)
    check = unittest.TestCase()
    comparisons,errors,callback_reads = 0,[],0
    for i,(expected,actual) in enumerate(zip(python,rust,strict=True)):
        check.assertEqual(actual.keys(),expected.keys())
        for kind,ref in expected.items():
            got = actual[kind]
            check.assertEqual(got.keys(),ref.keys(),(i,kind,got.get('status'),ref['status']))
            check.assertEqual(got['status'],ref['status'],(i,kind))
            for entry in ('poll','callback'):
                if entry not in ref:
                    continue
                a,b = ref[entry],got[entry]
                check.assertEqual(b['sequence'],a['sequence'],(i,kind,entry))
                check.assertEqual(b['pixels'],a['pixels'],(i,kind,entry))
                np.testing.assert_allclose(b['values'],a['values'],rtol=2e-5,atol=2e-5,err_msg=f'step={i}: {kind} {entry}')
                errors.append(max(abs(x-y) for x,y in zip(a['values'],b['values'])))
                comparisons+=1
                callback_reads+=entry=='callback'
    # Prove the tests actually covered queued and stale results in addition to current output.
    for step,kind,delta in ((22,14,1),(38,12,1),(70,14,1)):
        check.assertEqual(rust[step][kind]['poll']['sequence'],WARMUP+2+step-delta)
    check.assertEqual(rust[83][14]['status'],13)
    return dict(sdk=hashes['SRanipal'],client=hashes['ViveSR_Client'],steps=STEPS,
                verified_getters=comparisons-callback_reads,verified_callbacks=callback_reads,
                max_float_difference=max(errors),controlled_source_sequences=len(set(
                    result['poll']['sequence'] for row in rust for result in row.values() if 'poll' in result)),
                witnesses=[dict(step=s,actions=list(commands),modules={k:{'status':v['status'],
                           'source_sequence':v.get('poll',{}).get('sequence')} for k,v in rust[s].items()})
                           for s,commands in SCHEDULE.items()])


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host',type=Path,default=DEFAULT_HOST)
    parser.add_argument('sdks',type=Path,nargs='+')
    parser.add_argument('--python-only',action='store_true')
    parser.add_argument('--camera-worker',action='store_true')
    parser.add_argument('--wearable',action='store_true',help='Check the metadata-only camera worker without a stereo stream')
    args=parser.parse_args()
    if args.wearable and not args.camera_worker:
        parser.error('--wearable requires --camera-worker')
    if args.python_only:
        for path in args.sdks:
            if args.camera_worker:
                _,rows,_=trial(path.resolve(),None,camera=True,wearable=args.wearable)
                camera_witnesses(rows,args.wearable)
            else:
                _,rows=trial(path.resolve(),None)
            print(json.dumps([{k:{'status':v['status'],'seq':v.get('poll',{}).get('sequence')} for k,v in r.items()} for r in rows]))
    else:
        print(json.dumps(dict(scope='Original Windows clients, Python hosted predictors and native simulated USB',
                              physical_hardware=False,host_sha256=hashlib.sha256(args.host.read_bytes()).hexdigest(),
                              fixture_sha256=hashlib.sha256(fixture_binary().read_bytes()).hexdigest(),
                              builds=[(verify_camera(path.resolve(),args.host.resolve(),trial,wearable=args.wearable) if args.camera_worker
                                       else verify(path.resolve(),args.host.resolve()))
                                      for path in args.sdks]),indent=2))
