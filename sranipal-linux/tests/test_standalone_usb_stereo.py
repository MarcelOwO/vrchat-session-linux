"""Read stereo camera inference through production USB acquisition, SDK and VRCFT."""
from contextlib import ExitStack
import ctypes as C
from dataclasses import replace
from functools import partial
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
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.frames import EyeData, EyeDataV2, EYE_IMAGE_END, EYE_LEGACY_VALUES_END, EYE_VERBOSE_END
from sranipal_linux.live_readout import read_live_frame
from test_eye_service_integration import FakeTransport, desc, envelope, inner, typed, uint
from sranipal_linux.eye_session import EyeSession, SessionState
from sranipal_linux.tobii_commands import stream_subscribe
from sranipal_linux.tobii_link import ServiceLink
from test_rust_eye_acquisition import acquired_eye_frames, fixture_binary
from test_rust_eye_acquisition_vrcft import ModuleTrial
from test_rust_eye_replay import ASSETS, compare_payload, gaze, image, reference
from test_rust_eye_vrcft import APPLICATION, MODULE
from test_rust_hosted_eye_prediction import STEREO_LEVELS, compare_record
from test_standalone_host_vrcft import connected_to_host
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, ask, receive, standalone_host, stop_client

FIXTURE = 'eye_stream::driver::tests::usb::acquisition::stereo::stereo_for_external_reader'
CAMERA = 0x50b
GAZE = 0x505
SCENARIOS = ('accepted', 'denied', 'missing', 'early-pair', 'split-pair', 'early-denied')
EARLY = ('early-pair', 'split-pair', 'early-denied')


def wearable_lids(seq, blink):
    return (int((seq // 7) % 2 == 0), int((seq // 9) % 2 == 0)) if blink else (1, 1)


def tracker_gaze(seq, offset, *, x_fixed, blink=False):
    # The model trial holds the wearable lids open. Fallback trials use
    # independent binary blinks to detect any invented intermediate openness.
    message, offset = gaze(seq, offset, x_fixed=x_fixed)
    payload = message.payload
    for field, openness in zip((7, 13), wearable_lids(seq, blink)):
        prefix = desc(0x20bb9) + uint(field)
        old = prefix + typed(3, struct.pack('>i', 32768))
        if payload.count(old) != 1:
            raise AssertionError('Missing synthetic tracker openness')
        payload = payload.replace(old, prefix + typed(3, struct.pack('>i', openness * 65536)))
    return replace(message, payload=payload), offset


def python_subscription_boundary(early, post, accepted):
    """Replay actual Python session routing from the outstanding optional subscribe."""
    transport = FakeTransport()
    link = ServiceLink(transport, platform_channel=0, clock=lambda: 10.)
    link.open_platform_channel(20)
    session = EyeSession(link, response_profile='platform-service', allow_wearable_fallback=True)
    # Resume at a connected tracker with an acknowledged wearable stream. The
    # regular link now sends and correlates the optional subscription.
    session.subscribed.append(GAZE)
    session._stream_index = 1
    session._send(lambda n: stream_subscribe(n, CAMERA, backend='python'), SessionState.SUBSCRIBING)
    request_id, opcode = session.pending
    wire = lambda entry: envelope(entry[0].encode(backend='python'))
    for packet in early[:-1]:
        transport.reads.append(wire(packet))
        if session.poll(20):
            raise AssertionError('Python forwarded pre-ACK camera bytes')
    # One kernel read contains the last early image, the ACK, then new data.
    reply = envelope(inner(0x52, request_id, opcode, status=0 if accepted else 0x20000505))
    transport.reads.append(wire(early[-1]) + reply + wire(post[0]))
    seen = list(session.poll(20))
    for packet in post[1:]:
        transport.reads.append(wire(packet))
        seen.extend(session.poll(20))
    if session.subscribed != ([GAZE,CAMERA] if accepted else [GAZE]):
        raise AssertionError(session.subscribed)
    if [p.message for p in session.drain_auxiliary_events()] != [p[0] for p in early]:
        raise AssertionError('The Python router did not retain exactly the early packets as auxiliary')
    expected = [p[0] for p in post]
    if [p.message for p in seen] != expected:
        raise AssertionError('Unexpected post-ACK data sent to the Python predictor')
    link.close()
    return [(p.message, 0) for p in seen]


def fresh_predictor_reference(records, gaze_inputs_before_start):
    """A new predictor sees the retained camera pair on its first subsequent gaze input."""
    admitted = []
    for message, offset in records:
        if message.opcode==GAZE and gaze_inputs_before_start:
            gaze_inputs_before_start-=1
        else:
            admitted.append((message,offset))
    return reference(admitted,'htc-buffer')


def inputs(root, scenario, samples, source):
    early = []
    post = []
    if scenario in EARLY:
        for side in ((0,) if scenario == 'split-pair' else (0,1)):
            packet = image(side, 1, 1, level=(151, 208)[side])
            early.append(packet)
            (root / f'before-ack-{side}.image').write_bytes(packet[0].encode())
    for i, (seq, fixed) in enumerate(samples):
        levels = []
        if scenario == 'accepted' and i % 48 == 0:
            levels = list(enumerate(STEREO_LEVELS[i // 48]))
        elif scenario == 'early-pair' and i == 1:
            levels = list(enumerate(STEREO_LEVELS[0]))
        elif scenario == 'split-pair' and i == 0:
            levels = [(1, STEREO_LEVELS[0][1])]
        elif scenario == 'split-pair' and i == 1:
            levels = [(0, STEREO_LEVELS[0][0])]
        for side, level in levels:
            packet = image(side, seq, i // 48 + 1, level=level)
            post.append(packet)
            (root / f'{i}-{side}.image').write_bytes(packet[0].encode())
        post.append(source(seq, 0, x_fixed=fixed))
    accepted = scenario in ('accepted', 'early-pair', 'split-pair')
    with patch.dict(os.environ, SRANIPAL_LINUX_WIRE='python', SRANIPAL_LINUX_INFERENCE='python',
                    SRANIPAL_LINUX_EYE_NUMERICS='python'):
        admitted = python_subscription_boundary(early, post, accepted) if early else post
        frames = reference(admitted, 'htc-buffer' if accepted else 'wearable-only')
        hosted = fresh_predictor_reference(admitted,1) if accepted else {seq: frames[seq] for seq, _ in samples[1:]}
    return frames, hosted, len(early), sum(m.opcode == CAMERA for m, _ in admitted)


@enrolled_eye_sdk
def sdk_client():
    sdk = C.CDLL(str(SDK))
    print(json.dumps('ready'), flush=True)
    for line in sys.stdin:
        op = line.strip()
        if op == 'initialize':
            reply = [sdk.Initial(i, None) for i in (0, 2)]
        elif op == 'read':
            v1, v2 = EyeData(), EyeDataV2()
            buf = (C.c_ubyte * 20000)()
            photo, expression = C.c_int32(-1), C.c_int32(-1)
            statuses = [sdk.GetEyeData(C.byref(v1)), sdk.GetEyeData_v2(C.byref(v2))]
            ext = EyeDataV2()
            statuses.append(sdk.SRanipalLinux_GetEyeFrameCapabilities(C.byref(ext), buf, len(buf),
                                                                       C.byref(photo), C.byref(expression)))
            reply = dict(status=statuses, v1=bytes(v1).hex(), v2=bytes(v2).hex(), optimized=bytes(ext).hex(), v1_seq=v1.frame_sequence, v2_seq=v2.frame_sequence,
                         v1_lids=[v1.verbose.left.openness, v1.verbose.right.openness],
                         v2_lids=[v2.verbose.left.openness, v2.verbose.right.openness],
                         capability_seq=ext.frame_sequence, capabilities=[photo.value, expression.value],
                         capability_lids=[ext.verbose.left.openness, ext.verbose.right.openness],
                         preview_sha256=hashlib.sha256(bytes(buf)).hexdigest() if photo.value == 1 else None)
        elif op == 'release':
            reply = [sdk.Release(i) for i in (0, 2)]
        else:
            raise ValueError(op)
        print(json.dumps(reply), flush=True)


def run(scenario, *, vrcft=False):
    check = unittest.TestCase()
    accepted = scenario in ('accepted', 'early-pair', 'split-pair')
    # Hold each of three stereo poses through prediction warmup and filtering.
    count = 144 if scenario == 'accepted' else (6 if scenario in EARLY else 48)
    samples = [(i + 2, (i - count // 2) * 73728 // count) for i in range(count)]
    source = partial(tracker_gaze, blink=not accepted)
    with tempfile.TemporaryDirectory(prefix='srl-native-stereo-') as temp, ExitStack() as stack:
        root = Path(temp)
        (root / 'assets-path').write_text(str(ASSETS))
        (root / 'scenario').write_text(scenario)
        (root/'serve-controls-while-held').touch()
        expected, hosted, early_count, post_count = inputs(root, scenario, samples, source)
        producer_dir = root / 'frames'
        host, (master, _) = stack.enter_context(standalone_host(producer_dir))
        reader = root / 'sdk'
        reader.mkdir(mode=0o700)
        os.link(producer_dir / 'eye.ports', reader / 'eye.ports')
        env = {k:v for k,v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(HOME=temp, XDG_RUNTIME_DIR=temp, SRANIPAL_LINUX_FRAME_DIR=str(reader),
                   SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_EYE_ENABLED='1')
        client = subprocess.Popen([sys.executable, __file__, '--sdk'], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, env=env, text=True)
        stack.callback(stop_client, client)
        check.assertEqual(receive(client), 'ready')
        module = ModuleTrial() if vrcft else None
        if module:
            stack.callback(module.close)
        matched_sdk = 0
        max_error = 0.
        max_sdk_error = 0.
        initial_status = None
        connected = False
        images = set()
        previews = []
        directions = {'left_more_open': 0, 'right_more_open': 0}
        with acquired_eye_frames(root, samples, fixture=FIXTURE, source=source) as sequences:
            for seq in sequences:
                observed = read_live_frame('eye', directory=producer_dir, include_auxiliary=True)
                check.assertIsNotNone(observed)
                check.assertEqual(observed.data.frame_sequence, seq)
                check.assertEqual(observed.wearable_only, not accepted)
                predicted, aux = expected[seq]
                # The device's monotonic clock epoch varies between processes.
                # Compare the rest of the frame and every prediction and pixel.
                ref = EyeDataV2.from_buffer_copy(predicted)
                ref.timestamp = observed.data.timestamp
                err = compare_payload(check, bytes(observed.data) + observed.auxiliary, bytes(ref), aux)
                max_error = max(max_error, err)
                if seq == samples[0][0]:
                    check.assertEqual(ask(client, 'initialize'), [0, 0])
                sample = ask(client, 'read')
                if accepted:
                    pixels = observed.auxiliary[EYE_LEGACY_VALUES_END:EYE_IMAGE_END]
                    previews.append(hashlib.sha256(pixels).hexdigest())
                if seq == samples[0][0]:
                    initial_status = sample['status']
                if seq not in hosted:
                    # The camera already published the first input before the SDK modules started.
                    check.assertEqual(sample['status'], [13,13,13])
                    continue
                check.assertEqual(sample['status'], [0, 0, 0])
                check.assertEqual([sample[name] for name in ('v1_seq','v2_seq','capability_seq')], [seq]*3)
                check.assertEqual(sample['capabilities'], [int(accepted)]*2)
                sdk_frame, sdk_aux = hosted[seq]
                sdk_ref = EyeDataV2.from_buffer_copy(sdk_frame)
                sdk_ref.timestamp = observed.data.timestamp
                actual = bytes.fromhex(sample['v2'])
                check.assertEqual(bytes.fromhex(sample['optimized']),actual)
                max_sdk_error = max(max_sdk_error,compare_record(check,EyeDataV2,actual,bytes(sdk_ref)))
                legacy_ref = EyeData()
                legacy_ref.frame_sequence, legacy_ref.timestamp = seq, observed.data.timestamp
                legacy_ref.verbose = sdk_ref.verbose
                if accepted:
                    legacy_values = struct.unpack_from('<6f',sdk_aux,EYE_VERBOSE_END)
                    legacy_ref.no_user = legacy_values[0]>0
                    legacy_ref.verbose.left.openness, legacy_ref.verbose.right.openness = legacy_values[2:4]
                    check.assertEqual(sample['preview_sha256'],previews[-1])
                    images.add(sample['preview_sha256'])
                else:
                    check.assertEqual(sample['v2_lids'],list(wearable_lids(seq,True)))
                    check.assertIsNone(sample['preview_sha256'])
                max_sdk_error = max(max_sdk_error,compare_record(check,EyeData,bytes.fromhex(sample['v1']),bytes(legacy_ref)))
                matched_sdk += 1
                if module:
                    module.observe(replace(observed,data=EyeDataV2.from_buffer_copy(actual)))
                    if module.child is None:
                        module.start(reader)
                    until = time.monotonic() + .025
                    while time.monotonic() < until and seq not in module.matched:
                        module.poll()
                        time.sleep(.002)
                    if module.initialized and not connected:
                        connected = connected_to_host(host.pid, module.child.pid, master)
            check.assertEqual(ask(client, 'release'), [0, 0])
        device = json.loads((root/'result.json').read_text())
        controls = json.loads((root/'usbfs.json').read_text())
        expected_streams = [[1220,GAZE]]
        if scenario != 'missing':
            expected_streams.append([1220,CAMERA])
        if accepted:
            expected_streams.append([1230,CAMERA])
        expected_streams.append([1230,GAZE])
        check.assertEqual([row[1:] for row in controls], expected_streams)
        if accepted:
            subscription = {'state': 'active'}
        elif scenario == 'missing':
            subscription = {'state': 'unavailable'}
        else:
            subscription = {'state': 'rejected', 'status': 0x20000505}
        expected_images = 3 if scenario == 'accepted' else (2 if accepted else 0)
        if accepted and early_count:
            check.assertEqual(previews[0], hashlib.sha256(bytes(20000)).hexdigest())
            check.assertNotEqual(previews[1], previews[0])
        check.assertEqual(device['image_subscription'], subscription)
        check.assertEqual(device['startup_image_events'], early_count)
        check.assertEqual(device['image_events'], post_count)
        check.assertEqual(device['rejected_image_events'], 0)
        check.assertEqual(device['stereo_pairs'], post_count // 2)
        check.assertEqual(device['image_model_runs'], expected_images)
        check.assertEqual(device['image_cache_hits'], len(samples) - expected_images if accepted else 0)
        check.assertEqual(device['frames_published'], len(samples))
        check.assertTrue(device['shutdown_acknowledged'])
        check.assertFalse((producer_dir/'eye.frame').exists())
        check.assertEqual(sorted(p.name for p in reader.iterdir()), ['eye.ports'])
        expected_sdk_images = expected_images-1 if accepted and early_count else expected_images
        check.assertEqual(len(images),expected_sdk_images)
        check.assertEqual(len(set(previews)),expected_images)
        check.assertEqual(matched_sdk,len(samples)-1)
        result = dict(scenario=scenario, producer=device, subscription_requests=controls,
                      sdk_frames_checked=matched_sdk, initial_getter_statuses=initial_status,
                      distinct_packed_previews=len(set(previews)), distinct_sdk_previews=len(images),
                      max_sdk_prediction_difference=max_sdk_error,
                      max_prediction_difference=max_error)
        if early_count:
            result.update(pre_ack_packets_diverted_by_python=early_count, post_ack_images_forwarded_by_python=post_count,
                          first_preview_sha256=next(iter(previews), None),
                          second_preview_sha256=previews[1] if previews else None)
        if module:
            module.close()
            check.assertTrue(connected and module.report()['passed'], module.report())
            for vals in module.matched.values():
                left, right = vals[3], vals[7]
                if .3 < left < .7 and .3 < right < .7 and abs(left-right) > .05:
                    directions['left_more_open' if left > right else 'right_more_open'] += 1
            if accepted:
                check.assertTrue(all(n >= 8 for n in directions.values()), directions)
            else:
                check.assertGreaterEqual(len(module.matched), 8)
                for seq, vals in module.matched.items():
                    check.assertEqual((vals[3], vals[7]), wearable_lids(seq, True))
                check.assertEqual(set(directions.values()), {0})
            result['vrcft'] = dict(report=module.report(), isolated_host_connection=connected,
                                   matched_intermediate_eye_positions=directions)
        return result


@unittest.skipUnless(SDK.is_file() and DEFAULT_HOST.is_file() and ASSETS.exists() and shutil.which('cargo'),
                     'Requires native SDK, standalone host and eye model assets')
class NativeStereoSdkTests(unittest.TestCase):
    def test_usb_stereo_and_fallbacks_reach_sdk(self):
        for mode in SCENARIOS:
            with self.subTest(mode=mode):
                run(mode)


@unittest.skipUnless(all(p.is_file() for p in (SDK,DEFAULT_HOST,MODULE,APPLICATION/'VRCFaceTracking.ModuleProcess'))
                     and ASSETS.exists() and shutil.which('cargo'), 'Requires VRCFaceTracking and native build')
class NativeStereoModuleTests(unittest.TestCase):
    def test_usb_stereo_and_rejected_image_subscription_through_module(self):
        for mode in ('accepted', 'denied'):
            with self.subTest(mode=mode):
                run(mode, vrcft=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--sdk']:
        sdk_client()
    elif sys.argv[1:] == ['--report']:
        print(json.dumps(dict(scope='Native acquisition through simulated usbfs, CPU eye models and real SDK clients',
                              hardware_tested=False, sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest()
                              for p in (fixture_binary(), SDK, DEFAULT_HOST, MODULE)},
                              runs=[run(s, vrcft=s in ('accepted','denied')) for s in SCENARIOS]),indent=2))
    else:
        unittest.main()
