"""Replay stereo measurements through EyeRuntime, its linked SDK predictors and VRCFT."""
from contextlib import ExitStack, contextmanager
import ctypes as C
import hashlib
import itertools
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from enrolled_sdk import ENROLLED_CONFIG
from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.frames import EyeData, EyeDataV2
from sranipal_linux.gaze_filter import GazeSmoother
from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.readout import RecordedEyeInput
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.rust_library import default_library
from sranipal_linux.tobii_link import UsbServiceMessage
from test_rust_eye_replay import ASSETS, FRAME_SIZE, ROOT, compare_payload
from test_rust_eye_replay_vrcft import FRAME_COUNT, PER_IMAGE, ReplayTrial, records
from test_rust_eye_vrcft import APPLICATION, MODULE

SDK = ROOT / 'build/native/libSRanipal.so'
STEREO_LEVELS = ((75, 130), (75, 70), (70, 85))


@contextmanager
def private_runtime(root):
    env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
    env["SRANIPAL_LINUX_ASSETS"] = str(ASSETS)
    env.update(HOME=str(root), XDG_STATE_HOME=str(root), XDG_RUNTIME_DIR=str(root),
               XDG_DATA_HOME=str(root), XDG_CONFIG_HOME=str(root), XDG_CACHE_HOME=str(root),
               SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG),
               SRANIPAL_LINUX_FRAME_DIR=str(root), SRANIPAL_LINUX_EYE_ENABLED='1',
               SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_RUST_LIBRARY=str(default_library()))
    with patch.dict(os.environ, env, clear=True):
        yield


def source(predictor, gaze_clock):
    decoder = RecordedEyeInput(0, False)
    runtime = EyeRuntime(decoder, pipeline=predictor, association='htc-buffer', publish_eye_image=True,
                         gaze_smoother=GazeSmoother(), gaze_clock=gaze_clock)
    return SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=runtime)


def model(backend):
    if backend == 'rust':
        from sranipal_linux.rust_eye_predictor import RustEyePredictor
        return RustEyePredictor(ASSETS)
    return EyePipeline(ASSETS)


def sdk_run(backend):
    """Continuous and registered paths have separate prediction histories."""
    check = unittest.TestCase()
    output = []
    costs = {'changed_image': [], 'repeated_image': []}
    with tempfile.TemporaryDirectory() as name, ExitStack() as cleanup:
        root = Path(name)
        cleanup.enter_context(private_runtime(root))
        predictor = model(backend)
        if backend == 'rust':
            cleanup.callback(predictor.close)
        sdk = C.CDLL(str(SDK))
        sdk.SRanipalLinux_DestroyRuntimeConnection()
        cleanup.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)

        seq = 1
        gaze_clock = lambda: 1. + seq * .012
        service = source(predictor, gaze_clock)
        runtime = service.runtime
        cleanup.callback(runtime.close)
        host = RuntimeHost(service)
        master, _ = host.start(0, 0)
        cleanup.callback(host.close)
        os.environ['SRANIPAL_LINUX_MASTER_PORT'] = str(master)
        sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
        for kind in (0, 2):
            check.assertEqual(sdk.Initial(kind, None), 0)
            cleanup.callback(sdk.Release, kind)
        check.assertEqual(host._hosted_eye.numeric_backend, backend)
        engine = host._hosted_eye
        for message, offset in records(STEREO_LEVELS):
            if message.opcode == 0x505:
                seq += 1
                # Split each continuous history, run both bypasses while the
                # registered predictors still need shared raw inference, then resume.
                if seq in (50, 54, 58, 62):
                    runtime.set_prediction_bypass(12, 50 <= seq < 58)
                    runtime.set_prediction_bypass(14, 54 <= seq < 62)
            runtime.session.offset = offset
            runtime.consume(UsbServiceMessage(0, message))
            if message.opcode != 0x505:
                continue
            frame = read_live_frame('eye', directory=root, include_auxiliary=True)
            check.assertEqual(frame.data.frame_sequence, seq)
            aux = frame.auxiliary
            legacy, modern = EyeData(), EyeDataV2()
            check.assertEqual(sdk.GetEyeData(C.byref(legacy)), 0)
            check.assertEqual(sdk.GetEyeData_v2(C.byref(modern)), 0)
            check.assertEqual((legacy.frame_sequence, modern.frame_sequence), (seq, seq))
            output.append((bytes(frame.data) + aux, bytes(legacy), bytes(modern)))
            costs['changed_image' if (seq - 2) % PER_IMAGE == 0 else 'repeated_image'].append(runtime.last_image_pipeline_ns)
            if seq == PER_IMAGE + 1:
                # Retain the pipeline just as eye_service_cli.run does on a
                # confirmed reconnect. The camera pair starts empty again.
                service.state.value = 'closed'
                runtime.close()
                check.assertFalse((root / 'eye.frame').exists())
                service = source(predictor, gaze_clock)
                runtime = service.runtime
                cleanup.callback(runtime.close)
                host.replace_service(service)
                check.assertIs(host._hosted_eye, engine)
        cache = (predictor if backend == 'rust' else predictor.tracker).inference_cache_info
        check.assertEqual(cache['actual_model_runs'], 3)
        check.assertEqual(cache['cache_hits'], FRAME_COUNT - 3)
        check.assertEqual(engine.missing_raw_inputs, 0)
        check.assertEqual(len(output), FRAME_COUNT)
    return output, dict(cache=cache, processing_and_publication_median_us={
        group: round(statistics.median(ns)/1000, 2) for group, ns in costs.items()})


def compare_record(check, typ, actual, expected):
    """Masked predictions use the same tolerance as the standalone reference."""
    left, right = typ.from_buffer_copy(actual), typ.from_buffer_copy(expected)
    delta = 0.
    for side in ('left', 'right'):
        fields = [(getattr(left.verbose, side), getattr(right.verbose, side), 'openness')]
        if typ is EyeDataV2:
            expr = side + '_expression'
            fields.extend((getattr(left, expr), getattr(right, expr), key) for key in ('wide', 'squeeze', 'frown'))
        for a, b, key in fields:
            av, bv = getattr(a, key), getattr(b, key)
            np.testing.assert_allclose(av, bv, atol=2e-5, rtol=2e-5)
            delta = max(delta, abs(av-bv))
            setattr(a, key, 0.)
            setattr(b, key, 0.)
    check.assertEqual(bytes(left), bytes(right), 'Non-prediction SDK fields differ')
    return delta


def compare_sdk():
    check = unittest.TestCase()
    expected, py_stats = sdk_run('python')
    produced, rs_stats = sdk_run('rust')
    errors = [[], [], []]
    intermediate = {'v1': 0, 'v2': 0}
    for (p, legacy, modern), (ref, reference_legacy, reference_modern) in zip(produced, expected, strict=True):
        errors[0].append(compare_payload(check, p, ref[:FRAME_SIZE], ref[FRAME_SIZE:]))
        errors[1].append(compare_record(check, EyeData, legacy, reference_legacy))
        errors[2].append(compare_record(check, EyeDataV2, modern, reference_modern))
        for version, frame in (('v1', EyeData.from_buffer_copy(legacy)),
                               ('v2', EyeDataV2.from_buffer_copy(modern))):
            left, right = frame.verbose.left.openness, frame.verbose.right.openness
            if .3 < left < .7 and .3 < right < .7 and abs(left - right) > .05:
                intermediate[version] += 1
    for count in intermediate.values():
        check.assertGreaterEqual(count, 8)
    return {'frames_per_backend': len(produced), 'SDK_registrations_per_version': 1,
            'producer_generations': 2, 'continuous_bypass_changed_at': [50, 54, 58, 62],
            'registered_sdk_frames_with_asymmetric_intermediate_eyelids': intermediate,
            'max_absolute_prediction_error': dict(zip(
                ('continuous_frame_and_auxiliary', 'registered_sdk_v1', 'registered_sdk_v2'), map(max, errors))),
            'python': py_stats, 'rust': rs_stats}


def held_eyelids(matched_frames):
    """Find sustained fractional openness while gaze uniquely identifies new frames."""
    def group_key(sample):
        seq, (_, values) = sample
        return (seq - 2) // PER_IMAGE, round(values[3], 3), round(values[7], 3)

    longest = {}
    for (_, left, right), same in itertools.groupby(sorted(matched_frames.items()), group_key):
        if not (.3 < left < .7 and .3 < right < .7 and abs(left - right) > .05):
            continue
        direction = 'left_more_open' if left > right else 'right_more_open'
        observations = list(same)
        if len(observations) <= longest.get(direction, {}).get('distinct_frames', 0):
            continue
        start, (first_ms, _) = observations[0]
        end, (last_ms, _) = observations[-1]
        longest[direction] = {'first_sequence': start, 'last_sequence': end,
                              'distinct_frames': len(observations), 'source_duration_ms': last_ms - first_ms,
                              'left_openness_rounded': left, 'right_openness_rounded': right}
    return longest


def run_module(stream):
    check = unittest.TestCase()
    trial = ReplayTrial()
    with tempfile.TemporaryDirectory() as name, ExitStack() as resources:
        root = Path(name)
        resources.enter_context(private_runtime(root))
        predictor = model('rust')
        resources.callback(predictor.close)
        seq = 1
        service = source(predictor, lambda: 1. + .012 * seq)
        runtime = service.runtime
        resources.callback(runtime.close)
        host = RuntimeHost(service, announce=True)
        host.start(0, 0)
        resources.callback(host.close)
        try:
            for message, offset in stream:
                if message.opcode == 0x505:
                    seq += 1
                runtime.session.offset = offset
                runtime.consume(UsbServiceMessage(0, message))
                if message.opcode != 0x505:
                    continue
                trial.observe(read_live_frame('eye', directory=root))
                if trial.child is None:
                    trial.start(root)
                # Fresh module samples can be identified by their unique gaze.
                until = time.monotonic() + .025
                while seq not in trial.matches_by_sequence and time.monotonic() < until:
                    trial.poll()
                    time.sleep(.002)
            check.assertGreater(host.context_count, 0, 'Module did not register with private host')
        finally:
            trial.close()
        check.assertTrue(trial.report()['passed'], trial.report())
    return trial


def verify_module():
    check = unittest.TestCase()
    trial = run_module(records(STEREO_LEVELS))
    matches = trial.sdk_matches()
    check.assertGreaterEqual(matches['distinct_sdk_frames_matched'], 32)
    check.assertGreaterEqual(matches['distinct_sdk_frames_with_asymmetric_intermediate_eyelids'], 8)
    for span in matches['horizontal_gaze_span_by_eye'].values():
        check.assertGreater(span, .2)
    holds = held_eyelids(trial.matches_by_sequence)
    for direction in ('left_more_open', 'right_more_open'):
        check.assertIn(direction, holds)
        check.assertGreaterEqual(holds[direction]['distinct_frames'], 8)
        check.assertGreaterEqual(holds[direction]['source_duration_ms'], 84)
    return {'module': trial.report(), 'sdk_matches': matches, 'held_eyelids': holds}


@unittest.skipUnless(default_library().is_file() and SDK.is_file(), 'Build the Rust predictor and Linux SDK')
class HostedRustEyeTests(unittest.TestCase):
    def test_both_registered_sdk_versions_match_python_reference_across_reconnect_and_bypass(self):
        compare_sdk()

    @unittest.skipUnless(MODULE.is_file() and MODULE.with_name('libSRanipal.so').is_file()
                         and (APPLICATION / 'VRCFaceTracking.ModuleProcess').is_file(), 'Requires the Linux VRCFT module')
    def test_isolated_module_reads_changing_eyelids_from_camera_inference(self):
        verify_module()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps({'scope': 'Generated stereo images and measurements, Python-hosted Rust prediction, private ViveSR host, compiled SDKs and isolated VRCFaceTracking.',
                          'hardware_tested': False,
                          'command': 'OPENBLAS_NUM_THREADS=2 PYTHONPATH=src:tests .venv/bin/python tests/test_rust_hosted_eye_prediction.py --report',
                          'comparison': 'All SDK bytes must match the Python pipeline except predicted values, compared with atol=rtol=0.00002. Each unified eye tuple matches one known SDK sequence and timestamp through its unique gaze.',
                          'timing': 'Single replay pass per backend including image packing, prediction and file publication. There are three changed images and 141 repeated images. Hold durations use source timestamps.',
                          'sha256': {key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in
                                     [('rust_predictor', default_library()), ('sdk', SDK), ('module', MODULE),
                                      ('module_sdk', MODULE.with_name('libSRanipal.so'))]},
                          'sdk_comparison': compare_sdk(), 'vrcft': verify_module()}, indent=2))
    else:
        unittest.main()
