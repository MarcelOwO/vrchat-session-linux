"""Exercise live per-predictor Boolean settings through original Windows clients on simulated USB."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from functools import partial
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from sranipal_linux.frames import EyeDataV2, Verbose, EYE_IMAGE_END, EYE_LEGACY_VALUES_END, EYE_VERBOSE_END
from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_acquisition import acquired_eye_frames, fixture_binary
from test_rust_eye_replay import ASSETS, compare_payload, image, reference
from test_standalone_sdk_clients import DEFAULT_HOST, ask, receive, standalone_host, stop_client
from test_standalone_usb_stereo import FIXTURE, STEREO_LEVELS, tracker_gaze
from verify_windows_standalone_eye_parameters import build_probe
from verify_windows_standalone_usb_stereo import digest

WARMUP = 256
PER_PHASE = 96
POSE_CHANGE = 24
SOURCE = partial(tracker_gaze, blink=True)

# The prior pose remains stable during each API transaction. The new pose then
# separates ongoing prediction from the retained slots of a bypassed predictor.
PHASES = (
    (None, False, False),
    ('bypass 12 1', True, False),
    ('bypass 14 1', True, True),
    ('pause 14', True, True),
    ('reinitialize 12', True, True),
    ('bypass 12 0', False, True),
    ('replace 14', False, False),
    ('bypass 12 1', True, False),
    ('bypass 14 1', True, True),
    ('bypass 14 0', True, False),
    ('replace 12', False, False),
    ('bypass 14 1', False, True),
    ('bypass 12 1', True, True),
    ('newcontext', False, False),
)


def schedule():
    for index in range(WARMUP):
        yield -1, index, WARMUP
    for phase, (command, _, _) in enumerate(PHASES):
        # A new Windows connection can take most of the command interval.
        # Its two predictors then start cold, even after the camera has settled.
        duration = PER_PHASE + (64 if command == 'newcontext' else 0)
        for index in range(duration):
            yield phase, index, duration


def inputs(root):
    (root/'scenario').write_text('accepted')
    (root/'assets-path').write_text(str(ASSETS))
    records, samples, grouped = [], [], []
    for i, (phase, index, _) in enumerate(schedule()):
        seq = i+2
        fixed = ((i % 129)-64)*512
        samples.append((seq,fixed))
        packets = []
        if i == 0 or (phase>=0 and index==POSE_CHANGE):
            pose = 0 if i==0 else phase % len(STEREO_LEVELS)
            for eye,level in enumerate(STEREO_LEVELS[pose]):
                packet = image(eye,seq,pose+1,level=level)
                (root/f'{i}-{eye}.image').write_bytes(packet[0].encode())
                packets.append(packet)
        packets.append(SOURCE(seq,0,x_fixed=fixed))
        grouped.append(packets)
        records.extend(packets)
    with patch.dict(os.environ, SRANIPAL_LINUX_WIRE='python', SRANIPAL_LINUX_EYE_NUMERICS='python',
                    SRANIPAL_LINUX_INFERENCE='python'):
        return samples, grouped, reference(records,'htc-buffer')


@contextmanager
def python_source(directory, grouped, samples, *, gaze_ticks=None, wearable=False):
    from sranipal_linux.gaze_filter import GazeSmoother
    from sranipal_linux.eye_runtime import EyeRuntime
    from sranipal_linux.readout import RecordedEyeInput
    from sranipal_linux.runtime_host import RuntimeHost
    from sranipal_linux.tobii_link import UsbServiceMessage

    with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(directory), SRANIPAL_LINUX_INFERENCE='python',
                    SRANIPAL_LINUX_EYE_NUMERICS='python', SRANIPAL_LINUX_WIRE='python'):
        clock = RecordedEyeInput(0,False)
        tick = 0.
        filter_options = {} if gaze_ticks is None else dict(gaze_smoother=GazeSmoother(),gaze_clock=lambda:tick)
        association='wearable-only' if wearable else 'htc-buffer'
        with EyeRuntime(clock,association=association,publish_eye_image=not wearable,**filter_options) as runtime:
            host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming'),runtime=runtime))
            ports = host.start(8100,8101)
            def frames():
                nonlocal tick
                for (seq,_), packets in zip(samples,grouped):
                    if gaze_ticks is not None:
                        tick = (gaze_ticks[seq]//1_000_000)/1000.
                    for msg, offset in packets:
                        clock.offset = offset
                        runtime.consume(UsbServiceMessage(0,msg))
                    yield seq
            try:
                yield ports, frames(), host._hosted_eye
            finally:
                host.close()


def sdk_fields(buf, seq, frame, aux, check, camera_verbose, history, timestamps):
    raw = aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END]
    meta = struct.pack('<ii',seq,frame.timestamp)
    camera = raw+meta+camera_verbose
    check.assertEqual(len(buf), 20208+20032+20128)
    check.assertEqual(buf[:len(camera)],camera)
    start = len(camera)
    values = {}
    for kind,size in ((12,6),(14,30)):
        weights = struct.unpack_from(f'<{size}f',buf,start)
        start += size*4
        source, stamp = struct.unpack_from('<ii', buf, start+len(raw))
        # Stopping a predictor can leave one input in its two-element FIFO.
        # Its SDK publication carries the consumed input's own metadata.
        check.assertIn(source, (seq-1, seq), f'Predictor {kind} source at camera frame {seq}')
        source_aux = history[source][1]
        check.assertEqual(stamp, timestamps[source])
        check.assertEqual(buf[start:start+len(raw)], source_aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END])
        values[kind] = (source, weights)
        start += len(raw)+8
    return values


def run(sdk, host):
    check = unittest.TestCase()
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        hashes, env = build_probe(sdk, root)
        for var in ('DISPLAY','WAYLAND_DISPLAY'):
            env.pop(var,None)
        def close_wine():
            subprocess.run(['wineserver','-k'],env=env,timeout=15,check=False)
            subprocess.run(['wineserver','-w'],env=env,timeout=15,check=True)
        stack.callback(close_wine)
        subprocess.run(['wineboot','-i'],env=env,cwd=root,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL,timeout=90,check=True)
        samples, grouped, expected = inputs(root)
        frames = root/'frames'
        if host is None:
            ports, seqs, python_modules = stack.enter_context(python_source(frames,grouped,samples))
        else:
            _, ports = stack.enter_context(standalone_host(frames,executable=host,master_port=8100,alive_port=8101))
            seqs = stack.enter_context(acquired_eye_frames(root,samples,fixture=FIXTURE,source=SOURCE))
            python_modules = None
        workers = stack.enter_context(ThreadPoolExecutor(max_workers=1))
        pending = None
        tail = {}
        timestamps = {}
        reports = []
        continuous_error = 0.
        private_error = 0.
        def start_client():
            client = subprocess.Popen([root/'sr_runtime.exe',*map(str,ports),'--stereo-modules'],cwd=root,
                                      env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
            stack.callback(stop_client,client)
            return client

        def initialize(client):
            check.assertEqual(receive(client),'ready')
            return ask(client,'initialize')

        for i, (seq, (phase, index, duration)) in enumerate(zip(seqs, schedule(), strict=True)):
            live = read_live_frame('eye',directory=frames,include_auxiliary=True)
            check.assertIsNotNone(live)
            check.assertEqual(live.data.frame_sequence,seq)
            timestamps[seq] = live.data.timestamp
            oracle, aux_ref = expected[seq]
            ref = EyeDataV2.from_buffer_copy(oracle)
            ref.timestamp = live.data.timestamp
            continuous_error = max(continuous_error,compare_payload(
                check,bytes(live.data)+live.auxiliary,bytes(ref),aux_ref))
            if i==0:
                proc = start_client()
                pending = workers.submit(initialize,proc)
            if i<WARMUP:
                if pending is not None and pending.done():
                    check.assertEqual(pending.result(),0)
                    pending = None
                if pending is not None:
                    time.sleep(.06)
                continue
            command, legacy, modern = PHASES[phase]
            if index==0:
                last_sources = {}
                check.assertIsNone(pending,'Previous command did not finish during its frame interval')
                if command=='newcontext':
                    def replace_context():
                        nonlocal proc
                        check.assertEqual(ask(proc,'endcontext'),0)
                        check.assertEqual(proc.wait(timeout=8),0)
                        proc = start_client()
                        return initialize(proc)
                    pending = workers.submit(replace_context)
                elif command:
                    pending = workers.submit(ask,proc,command)
                reports.append(dict(command=command or 'initialize',status=0 if pending is None else None,
                                    snapshots=0,measured_pairs=set(),legacy_bypass=legacy,v2_bypass=modern))
                if command=='reinitialize 12':
                    # Releasing then reinitializing retains the Boolean and clears the numeric output.
                    tail[12] = (0.,)*3
            if pending is not None:
                if pending.done():
                    reports[-1]['status'] = pending.result()
                    check.assertEqual(reports[-1]['status'],0,command)
                    pending = None
                else:
                    # Reopening the entire Windows connection may take several seconds.
                    # Keep providing fresh camera data throughout client teardown and startup.
                    limit = PER_PHASE-36 if command=='newcontext' else POSE_CHANGE
                    if index>=limit:
                        raise AssertionError(f'{command} pending at sequence {seq}')
                    time.sleep(.18 if command=='newcontext' else .04)
            if index<duration-24:
                continue
            check.assertEqual(ask(proc,'read'),[0,0,0],(command,seq))
            camera_verbose = (python_modules.read(11).fields[3] if python_modules
                              else live.auxiliary[:EYE_VERBOSE_END])
            values = sdk_fields((root/'stereo-read.bin').read_bytes(),seq,live.data,live.auxiliary,
                                check,camera_verbose,expected,timestamps)
            measured = Verbose.from_buffer_copy(aux_ref)
            lids = (measured.left.openness,measured.right.openness)
            reports[-1]['measured_pairs'].add(lids)
            for kind, bypass, offset, count in ((12,legacy,EYE_VERBOSE_END,6),(14,modern,EYE_IMAGE_END,30)):
                source, weights = values[kind]
                if kind in last_sources:
                    check.assertEqual(source,last_sources[kind]+1)
                last_sources[kind] = source
                source_aux = expected[source][1]
                if bypass:
                    original = Verbose.from_buffer_copy(source_aux)
                    wanted = (0.,original.left.openness,original.right.openness,*tail[kind])
                else:
                    # After 48 settled image frames these three poses reach their steady numerical output.
                    wanted = struct.unpack_from(f'<{count}f',source_aux,offset)
                np.testing.assert_allclose(weights,wanted,rtol=2e-5,atol=2e-5,
                                           err_msg=f'phase={command}, seq={seq}, predictor={kind}')
                if not bypass:
                    tail[kind] = wanted[3:]
                private_error = max(private_error,max(abs(x-y) for x,y in zip(wanted,weights)))
            if lids==(1.,0.) and 'sample' not in reports[-1]:
                reports[-1]['sample'] = dict(sequence=seq, measured_openness=lids,
                    continuous_first_four=struct.unpack_from('<4f',aux_ref,EYE_IMAGE_END),
                    legacy_source_sequence=values[12][0],v2_source_sequence=values[14][0],
                    sdk_legacy_first_four=values[12][1][:4],sdk_v2_first_four=values[14][1][:4])
            reports[-1]['snapshots']+=1
        check.assertEqual(ask(proc,'release'),0)
        check.assertEqual(proc.wait(timeout=8),0)
        for row in reports:
            check.assertEqual(row['snapshots'],24)
            row['measured_pairs']=sorted(row['measured_pairs'])
            check.assertEqual(len(row['measured_pairs']),4)
        acknowledged = None
        if host is not None:
            device = json.loads((root/'result.json').read_text())
            acknowledged = device['shutdown_acknowledged']
            check.assertTrue(acknowledged)
        return dict(sdk=hashes['SRanipal'],client=hashes['ViveSR_Client'],continuous_frames=len(samples),
                    maximum_continuous_error=continuous_error,maximum_sdk_error=private_error,phases=reports,
                    shutdown_acknowledged=acknowledged)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host',type=Path,default=DEFAULT_HOST)
    parser.add_argument('--python-host',action='store_true',help='Use the Python hosted modules as an independent reference')
    parser.add_argument('sdk_directories',type=Path,nargs='+')
    args=parser.parse_args()
    scope = ('Python hosted runtime with recorded camera events' if args.python_host
             else 'Native Rust host and simulated USB device')
    print(json.dumps(dict(scope=scope,physical_hardware=False,
                          host_sha256=None if args.python_host else digest(args.host.read_bytes()),
                          fixture_sha256=None if args.python_host else digest(fixture_binary().read_bytes()),
                          builds=[run(sdk.resolve(),None if args.python_host else args.host.resolve())
                                  for sdk in args.sdk_directories]),indent=2))
