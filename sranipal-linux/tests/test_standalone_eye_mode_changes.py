"""Keep the same SDK callbacks, getters and VRCFaceTracking process across producer capability changes."""
from contextlib import ExitStack
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.frames import EyeData, EyeDataV2, Verbose, publish
from test_rust_eye_vrcft import APPLICATION, MODULE, TRIAL
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, ask, receive, standalone_host, stop_client

# Distinct raw and processed openness exposes stale predictor values in either direction.
PHASES = (('wearable', 0., 1.), ('stereo', .375, .625),
          ('wearable', 1., 0.), ('stereo', .5625, .4375))


@enrolled_eye_sdk
def sdk_reader(version):
    sdk = C.CDLL(str(SDK))
    typ = EyeDataV2 if version else EyeData
    suffix = '_v2' if version else ''
    queue = []
    @C.CFUNCTYPE(None, C.POINTER(typ))
    def callback(p):
        d = p.contents
        queue.append([d.frame_sequence, d.verbose.left.openness, d.verbose.right.openness])
        del queue[:-24]
    getter = getattr(sdk, 'GetEyeData' + suffix)
    reg = getattr(sdk, 'RegisterEyeDataCallback' + suffix)
    unreg = getattr(sdk, 'UnregisterEyeDataCallback' + suffix)
    print(json.dumps('ready'), flush=True)
    for cmd in sys.stdin:
        if cmd.strip() == 'init':
            result = [sdk.Initial(version * 2, None), reg(callback)]
        elif cmd.strip() == 'callbacks':
            result = queue.copy()
        elif cmd.strip() == 'data':
            d = typ()
            s = getter(C.byref(d))
            result = [s, d.frame_sequence, d.verbose.left.openness, d.verbose.right.openness]
            if version:
                frame = EyeDataV2()
                pixels = (C.c_ubyte * 20000)()
                img, expr = C.c_int32(-1), C.c_int32(-1)
                s = sdk.SRanipalLinux_GetEyeFrameCapabilities(C.byref(frame), pixels, len(pixels),
                                                                C.byref(img), C.byref(expr))
                result += [s, frame.frame_sequence, frame.verbose.left.openness, frame.verbose.right.openness,
                           img.value, expr.value, pixels[0]]
            else:
                buf, values = (C.c_ubyte * 20000)(), (C.c_float * 6)()
                photo, predicted = C.cast(buf, C.c_void_p), C.cast(values, C.c_void_p)
                s = sdk.GetEyeDataAndImage(C.byref(d), C.byref(photo), C.byref(predicted))
                result += [s, buf[0]]
        elif cmd.strip() == 'close':
            result = [unreg(callback), sdk.Release(version * 2)]
        else:
            raise ValueError(cmd)
        print(json.dumps(result), flush=True)


def publication(frames, seq, ordinal, mode, left, right):
    frame = EyeDataV2(frame_sequence=seq, timestamp=seq)
    for eye, x, openness in ((frame.verbose.left, ordinal / 8, left), (frame.verbose.right, -ordinal / 8, right)):
        eye.validity = 14
        eye.direction.x, eye.direction.z = x, 1
        eye.pupil_diameter_mm, eye.openness = 4, openness
    aux = bytes(frame.verbose)
    if mode == 'stereo':
        raw = Verbose.from_buffer_copy(aux)
        raw.left.openness = raw.right.openness = 1
        values = [1, 0, left, right, .25, .75] + [0.] * 24
        frame.no_user = 1
        frame.left_expression.wide, frame.right_expression.wide = values[4:6]
        aux = bytes(raw) + struct.pack('<6f', *values[:6]) + bytes([ordinal]) * 20000 + struct.pack('<30f', *values)
    publish(frame, directory=frames, eye_aux=aux)
    return frame


def verify(*, module=False, package=None):
    check = unittest.TestCase()
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        frames, reader = root/'frames', root/'reader'
        reader.mkdir(mode=0o700)
        host, _ = stack.enter_context(standalone_host(frames))
        os.link(frames/'eye.ports', reader/'eye.ports')
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_FRAME_DIR=str(reader),
                   HOME=str(reader), XDG_RUNTIME_DIR=str(reader))
        trial = None
        if module:
            if package:
                bridge = Path(package)
                check.assertEqual(hashlib.sha256((bridge/'libSRanipal.so').read_bytes()).digest(),
                                  hashlib.sha256(SDK.read_bytes()).digest())
            else:
                bridge = root/'bridge'
                bridge.mkdir()
                shutil.copy2(MODULE, bridge/MODULE.name)
                shutil.copy2(SDK, bridge/'libSRanipal.so')
            trial = TRIAL.ModuleEyeTrial(bridge/MODULE.name, APPLICATION)
            stack.callback(trial.close)
        peers = []
        for version in (0, 1):
            peer = subprocess.Popen([sys.executable, __file__, '--client', str(version)], env=env,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            stack.callback(stop_client, peer)
            check.assertEqual(receive(peer), 'ready')
            peers.append(peer)
        phases = []
        for i, (mode, left, right) in enumerate(PHASES, start=1):
            seq = i * 1000
            def tick():
                nonlocal seq
                seq += 1
                frame = publication(frames, seq, i, mode, left, right)
                if trial:
                    trial.latest_samples = {trial.sdk_values(frame): time.monotonic_ns()}
                    if trial.child is None:
                        trial.start(reader)
                    trial.poll()
                return seq
            tick()
            if i == 1:
                for peer in peers:
                    check.assertEqual(ask(peer,'init'), [0,0])
            # No client-side getter drives the transition. Existing callbacks alone
            # must follow a new producer, including first-time predictor attachment.
            first = i * 1000
            start_matches = trial.matches if trial else 0
            deadline = time.monotonic() + 6
            while True:
                tick()
                seen = [any(n > first and (a,b) == (left,right) for n,a,b in ask(p,'callbacks')) for p in peers]
                if all(seen) and (not trial or trial.matches >= start_matches + 2):
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError((mode, i, seen, [ask(p,'callbacks') for p in peers], trial.report() if trial else None))
                time.sleep(.008)
            n = tick()
            modern_image = int(mode == 'stereo')
            v1, v2 = [ask(p,'data') for p in peers]
            check.assertEqual(v1, [0,n,left,right,0 if modern_image else 13,i if modern_image else 0])
            check.assertEqual(v2, [0,n,left,right,0,n,left,right,modern_image,modern_image,
                                   i if modern_image else 0])
            phases.append(dict(layout=mode, openness=[left,right], callback_both_versions=all(seen),
                               getter_versions=[v1,v2], vrcft_matches=trial.matches-start_matches if trial else None))
            (frames/'eye.frame').unlink()
            for peer in peers:
                check.assertEqual(ask(peer,'data')[0], 13)
        for peer in peers:
            check.assertEqual(ask(peer,'close'),[0,0])
        if trial:
            trial.close()
            check.assertTrue(trial.teardown)
            check.assertIsNone(trial.error)
        check.assertIsNone(host.poll())
        check.assertEqual(list(reader.glob('*.frame')), [])
        binaries = [DEFAULT_HOST, SDK]
        if trial:
            binaries.extend((trial.module, trial.executable))
        return {'hardware_tested':False, 'phases':phases, 'same_sdk_processes':True, 'same_vrcft_process':bool(module),
                'teardown_acknowledged':trial.teardown if trial else None,
                'sha256': {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in binaries}}


@unittest.skipUnless(DEFAULT_HOST.is_file() and SDK.is_file(),'Build the standalone host and SDK')
class EyeModeChanges(unittest.TestCase):
    def test_sdk_can_start_before_the_first_wearable_sample(self):
        from test_rust_eye_replay import capture, gaze, image
        replay = DEFAULT_HOST.with_name('sranipal-eye-replay')
        if not replay.is_file():
            self.skipTest('Build the standalone eye replay')
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            frames, reader = root / 'frames', root / 'reader'
            reader.mkdir(mode=0o700)
            stack.enter_context(standalone_host(frames))
            os.link(frames / 'eye.ports', reader / 'eye.ports')
            env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
            env.update(SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_FRAME_DIR=str(reader),
                       HOME=str(reader), XDG_RUNTIME_DIR=str(reader))
            peer = subprocess.Popen([sys.executable, __file__, '--client', '1'], env=env,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            stack.callback(stop_client, peer)
            self.assertEqual(receive(peer), 'ready')
            recording = root / 'delayed.eye'
            recording.write_bytes(capture([image(0, 1, 1), gaze(42, 0)], 'wearable-only'))
            producer = subprocess.Popen([replay, '--frame-dir', frames, '--input', recording,
                                         '--event-interval-ms', '1500', '--hold-last-ms', '500'],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            stack.callback(stop_client, producer)
            deadline = time.monotonic() + 5
            while not (frames / 'eye-camera.ready').exists() and time.monotonic() < deadline:
                self.assertIsNone(producer.poll())
                time.sleep(.005)
            self.assertTrue((frames / 'eye-camera.ready').exists())
            self.assertFalse((frames / 'eye.frame').exists())
            self.assertEqual(ask(peer, 'init'), [0, 0])
            self.assertEqual(ask(peer, 'data')[0], 13)
            self.assertFalse((frames / 'eye.frame').exists())
            while not (frames / 'eye.frame').exists() and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertEqual(ask(peer, 'data')[:2], [0, 42])
            self.assertEqual(ask(peer, 'close'), [0, 0])

    def test_open_sdk_sessions_follow_changes(self):
        verify()

    @unittest.skipUnless(MODULE.is_file() and (APPLICATION/'VRCFaceTracking.ModuleProcess').is_file(), 'Requires VRCFaceTracking')
    def test_open_vrcft_session_follows_changes(self):
        verify(module=True)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--client']:
        sdk_reader(int(sys.argv[2]))
    elif sys.argv[1:2] == ['--report'] and len(sys.argv) <= 3:
        print(json.dumps(verify(module=True, package=sys.argv[2] if len(sys.argv) == 3 else None), indent=2))
    else:
        unittest.main()
