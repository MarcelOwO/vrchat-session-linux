"""Keep two SDK predictor handles on one Rust host across three producer processes."""
from contextlib import closing
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import time
import unittest

from sranipal_linux.frames import EYE_IMAGE_END, EYE_VERBOSE_END
from sranipal_linux.runtime_protocol import ModuleCommand
from test_runtime_global_modules import WireClient
from test_rust_eye_replay import EXE, FRAME_SIZE, capture, image, reference
from test_rust_eye_replay_vrcft import replay
from test_standalone_sdk_clients import DEFAULT_HOST, standalone_host
from test_standalone_usb_stereo import tracker_gaze

ATTRIBUTE = 'user.sranipal.sdk-eye-predictions.v1'


def wait_for(test, producer):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and producer.poll() is None:
        observed = test()
        if observed:
            return observed
        time.sleep(.003)
    raise AssertionError(f'Replay observation timed out, producer status {producer.poll()}')


def module_predictions(frames, camera_owner, camera_length):
    try:
        packet = (frames / 'eye-modules.frame').read_bytes()
    except FileNotFoundError:
        return {}
    if len(packet) < 40 or packet[:12] != b'SRLINUX1EYEM':
        raise AssertionError('Invalid module bundle')
    if packet[24:40] != camera_owner:
        return {}
    pos = 40 + camera_length
    entries = {}
    for kind, count in ((12, 6), (14, 30)):
        generation, = struct.unpack_from('<Q', packet, pos)
        pos += 8
        if generation:
            revision, published, mode, seq, stamp = struct.unpack_from('<QQBii', packet, pos)
            pos += 25 + EYE_VERBOSE_END + 20000
            values = struct.unpack_from(f'<{count}f', packet, pos)
            pos += 4 * count
            entries[kind] = (generation, revision, mode, seq, values)
    if pos != len(packet):
        raise AssertionError('Unexpected trailing module data')
    return entries


def current_predictions(frames):
    with (frames / 'eye.frame').open('rb') as camera:
        length = os.fstat(camera.fileno()).st_size - 24
        owner = os.getxattr(camera.fileno(), 'user.sranipal.eye-module-source.v1')
    return module_predictions(frames, owner, length)


def observe(frames, active, earliest):
    try:
        current = (frames / 'eye.frame').open('rb')
    except FileNotFoundError:
        return None
    with current:
        current.seek(24)
        payload = current.read()
        seq = struct.unpack_from('<i', payload, 4)[0]
        if seq < earliest:
            return None
        ordinary = struct.unpack_from('<6f', payload, FRAME_SIZE + EYE_VERBOSE_END)
        if not .05 < ordinary[2] < .95:
            return None
        owner = os.getxattr(current.fileno(), 'user.sranipal.eye-module-source.v1')
        try:
            # Unmanaged direct setters must be retired when the module assumes ownership.
            os.getxattr(current.fileno(), ATTRIBUTE)
            return None
        except OSError as error:
            if error.errno != errno.ENODATA:
                raise
    entries = module_predictions(frames, owner, len(payload))
    if active and (set(entries) != {12, 14} or any(e[2] != 2 or e[4][:3] != (0., 1., 1.)
                                                   for e in entries.values())):
        return None
    if not active and any(e[2] != 0 for e in entries.values()):
        return None
    return {'sequence': seq, 'continuous_left_eyelid': ordinary[2],
            'sdk_bypass_observed_in_both_versions': active,
            'module_source_sequences': {kind: entry[3] for kind, entry in entries.items()}}


def set_producer_bypass(frames, enabled):
    value = float(enabled)
    for op in (4, 5):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            client.connect(str(frames / 'eye-parameters.sock'))
            client.sendall(struct.pack('<8sId', b'SRPARAM1', op, value))
            with client.makefile('rb') as reader:
                if struct.unpack('<id', reader.read(12)) != (0, value):
                    raise AssertionError('The producer did not acknowledge the selected SDK bypass')


def start_predictors(client):
    handles = {}
    for kind in (11, 12, 14):
        status, handle = client.create(kind)
        if status or client.command(ModuleCommand.INITIALIZE, handle) or client.command(ModuleCommand.START, handle):
            raise AssertionError(f'Could not start predictor {kind}')
        handles[kind] = handle
    camera = handles.pop(11)
    for handle in handles.values():
        if client.request(16, camera, handle, 1)[0]:
            raise AssertionError('Could not link the SDK camera to its predictor')
    return camera, handles


def check_first_reads(client, handles, producer, expected, bypass):
    # Get the vector and sequence in one request. A replacement's file can
    # change before this process inspects the next version.
    result = {kind: {'held_reads': 0, 'first_success': None, 'successful_reads': 0} for kind in handles}
    minimum = {kind: 0 for kind in handles}
    # Image and origin validity are constant in this recording. A newly linked
    # predictor starts a cold Python-equivalent history at its first input,
    # independently of how many frames the continuous source already published.
    first_inputs = {kind: None for kind in handles}
    def sample():
        for kind, handle in handles.items():
            status, packet = client.output(handle, [0, 2])
            row = result[kind]
            if status == 13:
                row['held_reads'] += 1
                continue
            if status:
                raise AssertionError(f'Unexpected predictor {kind} status {status}')
            width, start = (6, EYE_VERBOSE_END) if kind == 12 else (30, EYE_IMAGE_END)
            *values, sequence = struct.unpack(f'<{width}fi', packet)
            if bypass:
                if values[:3] != [0., 1., 1.]:
                    raise AssertionError(f'Accepted uncontrolled v{kind} at {sequence}: {values[:3]}')
            else:
                candidates = first_inputs[kind]
                if candidates is None:
                    candidates = range(2, sequence + 1)
                matching = []
                for initial in candidates:
                    reference_index = 2 + sequence - initial
                    regular = struct.unpack_from(f'<{width}f', expected[reference_index][1], start)
                    if all(math.isclose(v, r, rel_tol=2e-5, abs_tol=2e-5) for v, r in zip(values, regular)):
                        matching.append(initial)
                if not matching:
                    raise AssertionError(f'Predictor {kind} history differs from Python at {sequence}: {values[:3]}')
                first_inputs[kind] = matching
            minimum[kind] = sequence
            if row['first_success'] is None:
                row['first_success'] = sequence
            row['successful_reads'] += 1
        return min(minimum.values()) >= 35
    wait_for(sample, producer)
    if not bypass:
        for kind in handles:
            result[kind]['matching_initial_source_sequences'] = first_inputs[kind]
    return result


def run():
    check = unittest.TestCase()
    with tempfile.TemporaryDirectory() as name:
        frames = Path(name) / 'frames'
        source = Path(name) / 'events'
        records = [image(side, 2, pair + 1, level=level)
                   for pair in range(6) for side, level in enumerate((75, 130))]
        records.extend(tracker_gaze(i, 12000*i, x_fixed=i*128) for i in range(2, 202))
        source.write_bytes(capture(records, 'htc-buffer'))
        expected = reference(records, 'htc-buffer')
        phases, pids = [], []
        with standalone_host(frames) as (_, (master, _)), closing(WireClient(master, os.getpid())) as client:
            with replay(frames, source, 15) as first:
                pids.append(first.pid)
                wait_for(lambda: observe(frames, False, 35), first)
                check.assertEqual(client.register(), 0)
                _, handles = start_predictors(client)
                for handle in handles.values():
                    check.assertEqual(client.request(20, handle, 0, 0, payload=b'\x01')[0], 0)
                phases.append(wait_for(lambda: observe(frames, True, 35), first))
            check.assertFalse((frames / 'eye-parameters.sock').exists())
            with replay(frames, source, 15) as second:
                pids.append(second.pid)
                # Query existing handles from the first visible file without a new setter.
                wait_for((frames / 'eye.frame').exists, second)
                replacement_reads = check_first_reads(client, handles, second, expected, True)
                phases.append(wait_for(lambda: observe(frames, True, 35), second))
                for kind, handle in handles.items():
                    status, values = client.output(handle, [0])
                    check.assertEqual(status, 0)
                    check.assertEqual(len(values), (6 if kind == 12 else 30)*4)
                    check.assertEqual(struct.unpack_from('<3f', values), (0., 1., 1.))
            check.assertFalse((frames / 'eye-parameters.sock').exists())
            check.assertEqual(client.request(2)[0], 0)  # Global DestroyContext in the gap.
            with replay(frames, source, 15) as third:
                pids.append(third.pid)
                # The new producer first accepts two independent private settings.
                # The old context's queued resets must clear both on this endpoint.
                wait_for((frames / 'eye-parameters.sock').exists, third)
                set_producer_bypass(frames, True)
                check.assertFalse((frames / 'eye.frame').exists(), 'The host must still be waiting for its first frame')
                wait_for((frames / 'eye.frame').exists, third)
                check.assertEqual(client.register(), 0)
                _, replacement_handles = start_predictors(client)
                reset_reads = check_first_reads(client, replacement_handles, third, expected, False)
                for earliest in (35, 41, 47):
                    phases.append(wait_for(lambda: observe(frames, False, earliest), third))
            check.assertEqual(len(set(pids)), 3)
        return {'scope': 'Three independent Rust replay processes and one persistent Rust SDK host',
                'hardware_tested': False, 'producer_processes': len(set(pids)),
                'sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (DEFAULT_HOST, EXE)},
                'replacement_module_reads': replacement_reads, 'after_destroy_module_reads': reset_reads,
                'initial_controlled': phases[0], 'reattached_without_new_sdk_setter': phases[1],
                'predictors_after_destroy_context_during_outage': phases[2:]}


@unittest.skipUnless(DEFAULT_HOST.is_file() and EXE.is_file(), 'Build the Rust SDK host and replay producer')
class PredictorRecoveryTests(unittest.TestCase):
    def test_replacement_and_deferred_reset(self):
        run()


if __name__ == '__main__':
    if sys.argv[1:] == ['--report']:
        print(json.dumps(run(), indent=2))
    else:
        unittest.main()
