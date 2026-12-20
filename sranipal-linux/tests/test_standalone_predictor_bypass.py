"""Exercise both native SDK setters and the VRCFT module during standalone eye replay."""
from contextlib import ExitStack
import ctypes as C
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.frames import EyeData, EyeDataV2, EYE_VERBOSE_END
from sranipal_linux.live_readout import read_live_frame
from test_rust_eye_replay import ASSETS, EXE, capture, image
from test_rust_eye_replay_vrcft import replay
from test_rust_eye_vrcft import APPLICATION, MODULE, TRIAL
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, standalone_host
from test_standalone_usb_stereo import tracker_gaze


def recording():
    # Fixed eye-camera pose, both measured lids open, and unique gaze per frame.
    for side, level in enumerate((75, 130)):
        yield image(side, 2, 1, level=level)
    for seq in range(2, 1202):
        yield tracker_gaze(seq, seq * 12000, x_fixed=(seq - 602) * 65)


@enrolled_eye_sdk
def run(module=False):
    check = unittest.TestCase()
    with tempfile.TemporaryDirectory() as name, ExitStack() as stack:
        root = Path(name)
        frames, reader = root / 'frames', root / 'reader'
        reader.mkdir(mode=0o700)
        source = root / 'recording'
        source.write_bytes(capture(recording(), 'htc-buffer'))
        stack.enter_context(standalone_host(frames))
        os.link(frames / 'eye.ports', reader / 'eye.ports')
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_FRAME_DIR=str(reader),
                   SRANIPAL_LINUX_EYE_ENABLED='1', XDG_RUNTIME_DIR=str(reader), HOME=str(reader))
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        proc = stack.enter_context(replay(frames, source, 10))
        sdk = C.CDLL(str(SDK))
        sdk.SRanipalLinux_DestroyRuntimeConnection()
        stack.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)
        deadline = time.monotonic() + 5
        while True:
            current = read_live_frame('eye', directory=frames)
            if current and current.data.frame_sequence > 50:
                break
            if time.monotonic() >= deadline or proc.poll() is not None:
                raise RuntimeError('Replay did not complete model warmup')
            time.sleep(.01)
        for kind in (0, 2):
            check.assertEqual(sdk.Initial(kind, None), 0)
            stack.callback(sdk.Release, kind)

        samples = {}
        @C.CFUNCTYPE(None, C.POINTER(EyeDataV2))
        def callback(pointer):
            d = pointer.contents
            samples[d.frame_sequence] = (d.verbose.left.openness, d.verbose.right.openness)
        check.assertEqual(sdk.RegisterEyeDataCallback_v2(callback), 0)
        stack.callback(sdk.UnregisterEyeDataCallback_v2, callback)
        trial = TRIAL.ModuleEyeTrial(MODULE, APPLICATION) if module else None
        if trial:
            trial.start(reader)
            stack.callback(trial.close)
        preview = (C.c_ubyte * 20000)()
        values = (C.c_float * 6)()
        image_ptr, value_ptr = C.cast(preview, C.c_void_p), C.cast(values, C.c_void_p)
        selectors = (sdk.SRanipalLinux_SetLegacyEyePredictionBypass,
                     sdk.SRanipalLinux_SetEyePredictionBypass_v2)
        def sdk_frames():
            one, two = EyeData(), EyeDataV2()
            legacy_status = sdk.GetEyeDataAndImage(C.byref(one), C.byref(image_ptr), C.byref(value_ptr))
            modern_status = sdk.GetEyeData_v2(C.byref(two))
            return (legacy_status, modern_status), one, two

        # Late-created SDK predictors start their own filters at their first
        # linked input. The fixed camera pose reaches the continuous reference
        # after warmup. Observe actual SDK frames for each version.
        warmup = (set(), set())
        deadline = time.monotonic() + 5
        while min(map(len, warmup)) < 64:
            if trial:
                trial.poll()
            statuses, one, two = sdk_frames()
            for status, frame, observed in zip(statuses, (one, two), warmup):
                check.assertIn(status, (0, 13))
                if status == 0 and (not trial or trial.initialized):
                    observed.add(frame.frame_sequence)
            if time.monotonic() >= deadline or proc.poll() is not None:
                raise AssertionError(('SDK model warmup', list(map(len, warmup)), statuses))
            time.sleep(.002)
        previous = (False, False)
        phases = []
        for legacy, modern in ((False, False), (True, False), (True, True), (False, True), (False, False)):
            for setter, old, new in zip(selectors, previous, (legacy, modern)):
                if old != new:
                    check.assertEqual(setter(int(new)), 0)
            previous = (legacy, modern)
            # The last publication predates the setter. Wait for a new input.
            first = read_live_frame('eye', directory=frames).data.frame_sequence + 2
            verified = {}
            matched = trial.matches if trial else 0
            if trial:
                trial.latest_samples.clear()
            deadline = time.monotonic() + 5
            while True:
                statuses, one, two = sdk_frames()
                for status in statuses:
                    check.assertIn(status, (0,) if verified else (0, 13))
                direct = read_live_frame('eye', directory=frames, include_auxiliary=True)
                seq = two.frame_sequence
                if statuses == (0, 0) and seq >= first and one.frame_sequence == seq == direct.data.frame_sequence:
                    measured = one.verbose
                    ordinary = struct.unpack_from('<6f', direct.auxiliary, EYE_VERBOSE_END)
                    check.assertEqual((measured.left.openness, measured.right.openness), (1., 1.))
                    check.assertTrue(.05 < direct.data.verbose.left.openness < .95)
                    if legacy:
                        check.assertEqual(list(values[:3]), [0., 1., 1.])
                    else:
                        check.assertAlmostEqual(values[2], ordinary[2], delta=.001)
                    if modern:
                        check.assertEqual(two.verbose.left.openness, 1.)
                    else:
                        check.assertAlmostEqual(two.verbose.left.openness, direct.data.verbose.left.openness, delta=.001)
                    verified[seq] = (two.verbose.left.openness, two.verbose.right.openness)
                    if trial:
                        trial.latest_samples[trial.sdk_values(two)] = direct.published_monotonic_ns
                if trial:
                    trial.poll()
                callbacks = sum(samples.get(n) == v for n,v in verified.items())
                if len(verified) >= 12 and callbacks >= 6 and (not trial or trial.matches >= matched+8):
                    break
                if time.monotonic() >= deadline or proc.poll() is not None:
                    raise AssertionError((legacy, modern, len(verified), callbacks, trial.report() if trial else None))
                time.sleep(.002)
            phases.append({'legacy_bypass':legacy, 'v2_bypass':modern, 'matched_getter_frames':len(verified),
                           'matched_callback_frames':callbacks, 'matching_module_updates':trial.matches-matched if trial else None})
        check.assertFalse(any(reader.glob('*.frame')))
        if trial:
            trial.close()
            check.assertTrue(trial.teardown)
            check.assertIsNone(trial.error)
        return {'phases':phases, 'sdk_warmup_frames':dict(zip(('legacy','v2'), map(len, warmup))),
                'sdk_frame_files_visible':False, 'hardware_tested':False,
                'module':trial.report() if trial else None}


@unittest.skipUnless(all(p.is_file() for p in (SDK, EXE, DEFAULT_HOST)), 'Build the native replay, host and SDK')
class StandalonePredictorBypass(unittest.TestCase):
    def test_sdk_controls_keep_continuous_output_and_other_version_independent(self):
        run()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(run(module=True), indent=2))
    else:
        unittest.main()
