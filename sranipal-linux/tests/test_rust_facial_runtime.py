"""Standalone native facial producer checked through the actual C SDK.

All images are synthetic, all publication directories temporary. No camera,
HID, display, running producer or installed VRCFT module is touched.
"""
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
from sranipal_linux.model_assets import asset_root
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import numpy as np
from sranipal_linux.frames import LipDataV1, LipDataV2
from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.lip_tracker import LipTrackerDual

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT/'rust/target/release/sranipal-facial'
ASSETS = asset_root()
REPORTS = []

def expression_patterns():
    """Two asymmetric synthetic stereo patterns with different active outputs."""
    y, x = np.ogrid[:100, :100]

    def stereo(background, ellipse, attenuation, shift):
        panel = np.where(ellipse < 1, background * attenuation, background)
        panel = np.clip(panel, 0, 255).astype(np.uint8)
        packed = np.concatenate([panel, np.roll(panel, shift, axis=1)], axis=1)
        return packed.repeat(4, axis=0).repeat(4, axis=1)

    first = stereo(
        112 - 140 * np.exp(-((x-60)/64)**2 - ((y-75)/64)**2),
        ((x-64)/39)**2 + ((y-69)/5)**2, .22, -8,
    )
    second = stereo(
        9 + 126 * np.exp(-((x-41)/13)**2 - ((y-35)/20)**2),
        ((x-36)/23)**2 + ((y-29)/17)**2, .66, 6,
    )
    return first, second


def write_replay(path, images, *, device=True, rollover=False):
    host_base = (1<<32) - 102 if rollover else (1<<32) + 100
    device_base = (1<<31) - 200 if rollover else (1<<32) + 200
    with path.open('wb') as stream:
        stream.write(struct.pack('<8sII', b'SRLREPL1', 320032, len(images)))
        for i, image in enumerate(images):
            stream.write(struct.pack('<IIQQII', 1000+i, 2000+i,
                (host_base+i*17)*1_000_000,
                (device_base+i*16)*1_000_000, 1, int(device)))
            stream.write(image.tobytes())

def environment(directory):
    env = {k:v for k,v in os.environ.items() if not k.startswith('SRANIPAL_')}
    env['SRANIPAL_LINUX_FRAME_DIR'] = str(directory)
    env['OPENBLAS_NUM_THREADS'] = '2'
    return env

def command(replay, directory, *extra):
    return [str(EXE), '--replay', str(replay), '--assets', str(ASSETS),
            '--frame-dir', str(directory), *extra]

def observe(spec):
    """Child process isolates all SDK global state and hosted-service discovery."""
    native=C.CDLL(spec['sdk'])
    native.Initial.argtypes=[C.c_int,C.c_void_p]
    native.Release.argtypes=[C.c_int]
    getters={1:native.GetLipData,3:native.GetLipData_v2}
    types={1:LipDataV1,3:LipDataV2}
    for k,g in getters.items():g.argtypes=[C.POINTER(types[k])]
    selected=[1,3] if spec['version']=='both' else [1 if spec['version']=='1' else 3]
    ready=set(); observations={str(k):{} for k in selected}; expired=set()
    child=subprocess.Popen(spec['command'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    stopped=False; deadline=time.monotonic()+20
    try:
        while child.poll() is None and time.monotonic()<deadline:
            for k in selected:
                if k not in ready:
                    if native.Initial(k,None)!=0:continue
                    ready.add(k)
                image=(C.c_ubyte*320000)()
                frame=types[k]();frame.image=C.addressof(image) if spec['preview'] else None
                result=getters[k](C.byref(frame))
                if result==0:
                    observations[str(k)][str(frame.frame)]={
                        'time':frame.time,'weights':list(frame.weights),
                        'preview_sha256':hashlib.sha256(bytes(image)).hexdigest() if spec['preview'] else None}
                elif result==13:
                    # Require the stale publication to still exist. Cleanup
                    # can also return DATA_NOT_FOUND while the writer exits.
                    root=Path(os.environ['SRANIPAL_LINUX_FRAME_DIR'])
                    if (root/('lip-v1.frame' if k==1 else 'lip.frame')).is_file():expired.add(k)
                else:raise AssertionError(('SDK getter',k,result))
            if spec.get('signal') and ready==set(selected) and not stopped:
                child.send_signal(spec['signal']);stopped=True
            time.sleep(.002)
        if child.poll() is None:raise TimeoutError('standalone facial replay exceeded deadline')
        stdout,stderr=child.communicate(timeout=3)
        after={str(k):getters[k](C.byref(types[k]())) for k in ready}
        return {'returncode':child.returncode,'stdout':stdout,'stderr':stderr,
                'observations':observations,'after':after,'expired':sorted(expired)}
    finally:
        if child.poll() is None:child.kill();child.communicate()
        for k in ready:native.Release(k)

def child_observe(spec, directory):
    result=subprocess.run([sys.executable,str(Path(__file__).resolve()),'--observe'],
        input=json.dumps(spec),capture_output=True,text=True,timeout=25,env=environment(directory))
    if result.returncode:raise AssertionError(result.stderr)
    return json.loads(result.stdout)

@unittest.skipUnless(EXE.is_file(),'Build sranipal-facial first')
class RustFacialRuntimeTests(unittest.TestCase):
    def test_replay_matches_python_both_versions_packing_timestamps_and_sdk_previews(self):
        sdk=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not sdk:self.skipTest('native SDK test library not selected')
        first, second = expression_patterns()
        # Stay above the presence threshold long enough to activate both kernels,
        # change the shape while active, then verify the absence transition.
        images = [first]*32 + [second]*8 + [np.zeros_like(first)]*2
        for version,packing,preview,timestamp in [('both','native',True,'host'),('1','swap-halves',True,'device'),('2','swap-halves',False,'host')]:
            with self.subTest(version=version,packing=packing),tempfile.TemporaryDirectory() as tmp:
                directory=Path(tmp)/'frames';replay=Path(tmp)/'recording.bin'
                write_replay(replay,images,rollover=True)
                # Always use the Python numerical reference, even in native-selected CI.
                with patch.dict(os.environ,SRANIPAL_LINUX_INFERENCE='python',SRANIPAL_LINUX_LIP_NUMERICS='python'):
                    tracker=LipTrackerDual(ASSETS)
                expected={};previews={};gate_frames=0
                for i,image in enumerate(images,1):
                    packed=np.roll(image,400,axis=1) if packing=='swap-halves' else image
                    stamp = ((1<<31)-200+(i-1)*16) if timestamp=='device' else (-102+(i-1)*17)
                    if stamp >= (1<<31):
                        stamp -= 1<<32
                    expected[i]=tracker.process_image(packed,frame_sequence=i,timestamp_ms=stamp)
                    gate_frames += tracker.postprocessor.expressions_active
                    previews[i]=hashlib.sha256(packed.tobytes()).hexdigest()
                extra=['--version',version,'--packing',packing,'--timestamp',timestamp,
                       '--replay-fps','35','--hold-last-ms','700']
                if not preview:extra.append('--no-preview')
                observed=child_observe({'sdk':sdk,'version':version,'preview':preview,
                    'command':command(replay,directory,*extra)},directory)
                self.assertEqual(observed['returncode'],0,observed['stderr'])
                report=json.loads(observed['stdout']);self.assertIsNone(report['error']);self.assertIsNone(report['cleanup_error'])
                self.assertEqual(report['model_runs'],len(images))
                self.assertEqual(report['metrics']['frames_published'],len(images))
                self.assertGreater(gate_frames,0)
                self.assertEqual(report['metrics']['expression_gate_frames'],gate_frames)
                self.assertEqual(report['metrics']['presence_above_threshold'],40)
                self.assertEqual(report['metrics']['pixel_changes'],2);self.assertTrue(report['eof']);self.assertFalse(report['sdk_hosted'])
                differences=[];sample_counts={}
                for k,frames in observed['observations'].items():
                    self.assertGreaterEqual(len(frames),10)
                    self.assertIn(str(len(images)),frames);sample_counts[k]=len(frames)
                    observed_stamps = [frame['time'] for frame in frames.values()]
                    self.assertLess(min(observed_stamps),0)
                    self.assertGreater(max(observed_stamps),0)
                    # Exclude the presence slot itself. Compare both active
                    # images after warmup, never using only zero outputs.
                    def weights_in_phase(start,end):
                        return np.array([frame['weights'][:26] for sequence,frame in frames.items()
                                         if start<=int(sequence)<=end])
                    first_active=weights_in_phase(27,32);second_active=weights_in_phase(33,40)
                    self.assertGreater(len(first_active),0);self.assertGreater(len(second_active),0)
                    self.assertGreater(np.max(first_active),.1);self.assertGreater(np.max(second_active),.1)
                    self.assertGreater(np.max(np.abs(first_active[-1]-second_active[-1])),.1)
                    for sequence,frame in frames.items():
                        reference=expected[int(sequence)][0 if k=='1' else 1]
                        self.assertEqual(frame['time'],reference.time)
                        np.testing.assert_allclose(frame['weights'],list(reference.weights),atol=2e-4,rtol=2e-4)
                        differences.append(float(np.max(np.abs(np.asarray(frame['weights'])-np.asarray(reference.weights)))))
                        if preview:self.assertEqual(frame['preview_sha256'],previews[int(sequence)])
                    self.assertEqual(observed['after'][k],13)
                    self.assertIn(int(k),observed['expired'])
                self.assertFalse(list(directory.glob('*.frame')))
                with FrameLease(('lip','lip-v1'),directory=directory):pass
                REPORTS.append({'version':version,'packing':packing,'preview':preview,'timestamp':timestamp,
                    'matched_sdk_sequences':sample_counts,'max_weight_difference':max(differences),
                    'runs':report['model_runs'],'gate_frames':gate_frames,
                    'presence_above_threshold':report['metrics']['presence_above_threshold'],
                    'stale_frames_rejected':True,'shutdown_invalidated':True})

    def test_python_lock_and_preflight_errors_do_not_disturb_an_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)/'frames';replay=Path(tmp)/'r.bin'
            write_replay(replay,[np.zeros((400,800),np.uint8)])
            with FrameLease(('lip-v1',),directory=directory) as owner:
                from sranipal_linux.frames import LipWireV1
                frame=LipWireV1();frame.frame=44;owner(frame)
                original=(directory/'lip-v1.frame').read_bytes()
                result=subprocess.run(command(replay,directory),capture_output=True,text=True,timeout=10,env=environment(directory))
                self.assertNotEqual(result.returncode,0);self.assertIn('already has a writer',result.stderr)
                self.assertEqual((directory/'lip-v1.frame').read_bytes(),original)
                with FrameLease(('lip',),directory=directory):pass
            for extra in [('--configure-facial-sensor',),('--packing','query-uvc'),('--device','/dev/video0'),('--reconnect-attempts','2')]:
                absent=Path(tmp)/'must-not-exist'
                result=subprocess.run(command(replay,absent,*extra),capture_output=True,text=True,timeout=5,env=environment(absent))
                self.assertNotEqual(result.returncode,0);self.assertFalse(absent.exists())
            for malformed in [b'bad',struct.pack('<8sII',b'SRLREPL1',320032,1)]:
                replay.write_bytes(malformed);absent=Path(tmp)/'must-not-exist'
                result=subprocess.run(command(replay,absent),capture_output=True,text=True,timeout=5,env=environment(absent))
                self.assertNotEqual(result.returncode,0);self.assertFalse(absent.exists())
            write_replay(replay,[np.zeros((400,800),np.uint8)])
            bad_assets=Path(tmp)/'wrong-assets';(bad_assets/'model/LPrediction').mkdir(parents=True)
            (bad_assets/'model/LPrediction/lip_opencl.json').write_bytes(b'{}')
            (bad_assets/'model/LPrediction/lip_opencl.params').write_bytes(b'bad')
            args=command(replay,Path(tmp)/'must-not-exist');args[args.index('--assets')+1]=str(bad_assets)
            result=subprocess.run(args,capture_output=True,text=True,timeout=5,env=environment(directory))
            self.assertNotEqual(result.returncode,0);self.assertFalse((Path(tmp)/'must-not-exist').exists())

    def test_signals_remove_frames_and_release_locks(self):
        sdk=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not sdk:self.skipTest('native SDK test library not selected')
        for sig in (signal.SIGINT,signal.SIGTERM):
            with self.subTest(signal=sig),tempfile.TemporaryDirectory() as tmp:
                directory=Path(tmp)/'frames';replay=Path(tmp)/'r.bin'
                write_replay(replay,[np.zeros((400,800),np.uint8)]*8)
                observed=child_observe({'sdk':sdk,'version':'both','preview':False,'signal':sig,
                    'command':command(replay,directory,'--no-preview','--replay-fps','2')},directory)
                self.assertEqual(observed['returncode'],0,observed['stderr'])
                report=json.loads(observed['stdout']);self.assertTrue(report['interrupted'])
                self.assertGreater(report['metrics']['frames_published'],0)
                self.assertFalse(list(directory.glob('*.frame')))
                self.assertEqual(observed['after'],{'1':13,'3':13})
                with FrameLease(('lip','lip-v1'),directory=directory):pass

    def test_missing_device_timestamp_fails_without_publication_and_releases_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)/'frames';replay=Path(tmp)/'r.bin'
            write_replay(replay,[np.zeros((400,800),np.uint8)],device=False)
            result=subprocess.run(command(replay,directory,'--timestamp','device'),capture_output=True,text=True,timeout=10,env=environment(directory))
            self.assertNotEqual(result.returncode,0)
            report=json.loads(result.stdout);self.assertEqual(report['metrics']['failure_stage'],'processing')
            self.assertEqual(report['model_runs'],0);self.assertFalse(list(directory.glob('*.frame')))
            with FrameLease(('lip','lip-v1'),directory=directory):pass

if __name__=='__main__':
    if sys.argv[1:]==['--observe']:print(json.dumps(observe(json.load(sys.stdin))))
    else:unittest.main()
