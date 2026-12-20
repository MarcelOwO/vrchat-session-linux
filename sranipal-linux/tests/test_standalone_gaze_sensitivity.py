"""Drive the standalone producer's gaze filters through two independent Linux SDK clients."""
from contextlib import ExitStack
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.frames import EyeData, EyeDataV2, Verbose
from sranipal_linux.gaze_filter import GazeSmoother
from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.timed_eye_capture import write_event, write_header
from test_eye_parameter_server import Parameter
from test_eye_service_integration import desc, event_wearable, typed, uint
from test_rust_eye_replay import EXE, capture, notification, reference
from test_rust_eye_replay_vrcft import replay
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, ask, receive, standalone_host, stop_client


def recording_events(count):
    """Vary every component of the six camera vectors in the captured wearable packets."""
    for sequence in range(1, count + 1):
        payload = bytearray(event_wearable(sequence))
        sign = 1 if sequence % 2 else -1
        for group, field in enumerate((2, 4, 8, 10, 18, 20)):
            key = desc(0x20bb9) + uint(field) + desc(0x31f42)
            start = payload.index(key) + len(key)
            vector = b''.join(typed(3, struct.pack('>i', sign * (3*group + axis + 1) * 2048))
                              for axis in range(3))
            payload[start:start + len(vector)] = vector
        yield notification(0x505, bytes(payload)), 0


PUPIL_CASES = ((.5, .5), (0., 0.), (None, 0.), (None, .5))
CALIBRATION_RESULTS = ([0, 0], [0, 1], [13, 0], [0, 0])


def write_pupil_capture(path):
    # Hold each configuration for four publications to accommodate independent
    # SDK queries. Absent fields differ from supplied zero pupil coordinates.
    with path.open('wb') as file:
        write_header(file, 'wearable-only', allow_partial=True)
        for n in range(64):
            payload = bytearray(event_wearable(n + 1))
            for field, y in zip((16, 17), PUPIL_CASES[n // 4 % 4]):
                original = (desc(0x20bb9) + uint(field) + desc(0x21f40) +
                            typed(4, struct.pack('>q', 1 << 41))*2)
                start = payload.index(original)
                if y is None:
                    del payload[start:start + len(original)]
                    descriptor, = struct.unpack_from('>I', payload, 5)
                    struct.pack_into('>I', payload, 5, descriptor - (1 << 16))
                else:
                    struct.pack_into('>q', payload, start + len(original) - 8, int(y * 2**42))
            write_event(file, notification(0x505, bytes(payload)), 0)


@enrolled_eye_sdk
def sdk_peer(kind):
    sdk = C.CDLL(str(SDK))
    frame_type, getter = (EyeData, sdk.GetEyeData) if kind == 0 else (EyeDataV2, sdk.GetEyeData_v2)
    getter.argtypes = [C.POINTER(frame_type)]
    sdk.GetEyeParameter.argtypes = [C.POINTER(Parameter)]
    sdk.SetEyeParameter.argtypes = [Parameter]
    sdk.IsUserNeedCalibration.argtypes = [C.POINTER(C.c_uint8)]
    sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
    sdk.Release.argtypes = [C.c_int32]
    print(json.dumps(kind), flush=True)
    for line in sys.stdin:
        args = line.split()
        if args[0] == 'start':
            value = sdk.Initial(kind, None)
        elif args[0] == 'release':
            value = sdk.Release(kind)
        elif args[0] == 'set':
            value = sdk.SetEyeParameter(Parameter.from_buffer_copy(bytes.fromhex(args[1])))
        elif args[0] == 'get':
            parameter = Parameter(-43)
            status = sdk.GetEyeParameter(C.byref(parameter))
            value = [status, bytes(parameter).hex()]
        elif args[0] == 'needed':
            needed = C.c_uint8(123)
            status = sdk.IsUserNeedCalibration(C.byref(needed))
            value = [status, needed.value]
        elif args[0] == 'frame':
            frame = frame_type(frame_sequence=-73)
            status = getter(C.byref(frame))
            value = [status, frame.frame_sequence, bytes(frame.verbose).hex()]
        else:
            raise ValueError(f'Unsupported client command {args!r}')
        print(json.dumps(value), flush=True)


def next_frame(directory, after=0):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        frame = read_live_frame('eye', directory=directory)
        if frame and frame.data.frame_sequence > after:
            return frame
        time.sleep(.002)
    raise TimeoutError(f'Producer published no new eye frame after {after}')


def double(value):
    return struct.pack('<d', value).hex()


@unittest.skipUnless(all(path.is_file() for path in (EXE, DEFAULT_HOST, SDK)),
                     'Build the standalone host, eye replay and Linux SDK')
class StandaloneSensitivityTests(unittest.TestCase):
    def test_crashed_replay_loses_its_camera_lease_and_registered_clients_recover(self):
        from signal import SIGKILL

        records = list(recording_events(84))
        raw = {seq: bytes(EyeDataV2.from_buffer_copy(frame).verbose)
               for seq, (frame, _) in reference(records, 'wearable-only').items()}
        bits = double(.2)
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            directory, readers = root / 'producer', root / 'sdk'
            stack.enter_context(standalone_host(directory))
            readers.mkdir(mode=0o700)
            os.link(directory / 'eye.ports', readers / 'eye.ports')
            env = {k: v for k,v in os.environ.items() if not k.startswith('SRANIPAL_')}
            env.update(SRANIPAL_LINUX_FRAME_DIR=str(readers), SRANIPAL_LINUX_HID_NODE='frame',
                       HOME=tmp, XDG_RUNTIME_DIR=tmp)
            peers = []
            for kind in (0, 2):
                peer = subprocess.Popen([sys.executable, __file__, '--sdk-peer', str(kind)], env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                stack.callback(stop_client, peer)
                self.assertEqual(receive(peer), kind)
                peers.append(peer)
            recording = root / 'source'
            recording.write_bytes(capture(records[:64], 'wearable-only'))
            with replay(directory, recording, 90) as producer:
                next_frame(directory)
                for peer in peers:
                    self.assertEqual(ask(peer, 'start'), 0)
                measured = {seq: Verbose.from_buffer_copy(data) for seq,data in raw.items()}
                self.compare_phase(directory, peers, measured, bits)
                kill_ns = time.monotonic_ns()
                producer.kill()
                self.assertEqual(producer.wait(timeout=3), -SIGKILL)
                self.assertTrue((directory / 'eye-parameters.sock').is_socket())
                self.assertTrue((directory / 'eye-modules.frame').is_file())
                # A fully formed eye.frame still passes the ordinary 500 ms
                # freshness test before AND after both real SDK calls.
                self.assertIsNotNone(read_live_frame('eye', directory=directory))
                for peer in peers:
                    self.assertEqual(ask(peer, 'frame')[:2], [13, -73])
                rejection_ms = (time.monotonic_ns() - kill_ns) / 1e6
                stale = read_live_frame('eye', directory=directory)
                self.assertIsNotNone(stale)
                for peer in peers:
                    self.assertEqual(ask(peer, 'get'), [0, bits])

            recording.write_bytes(capture(records[64:], 'wearable-only'))
            with replay(directory, recording, 90, hold_ms=1800) as replacement:
                # Record every new continuous tick. The host may restore the
                # filter before or after the first tick on this new process.
                inputs, outputs = {}, {}
                for seq in range(65, 85):
                    current = next_frame(directory, seq-1)
                    self.assertEqual(current.data.frame_sequence, seq)
                    self.assertEqual(bytes(current.data.verbose), raw[seq])
                    inputs[seq] = current.published_monotonic_ns // 1_000_000 / 1000
                    replies = [ask(peer, 'frame') for peer in peers]
                    for status, _, _ in replies:
                        self.assertIn(status, (0, 13))
                    if all(reply[:2] == [0, seq] for reply in replies):
                        self.assertEqual(replies[0][2], replies[1][2])
                        outputs[seq] = bytes.fromhex(replies[0][2])
                self.assertGreaterEqual(len(outputs), 8)
                self.assertGreaterEqual(sum(data != raw[seq] for seq,data in outputs.items()), 6)
                def matches(start):
                    oracle = GazeSmoother()
                    oracle.set_sensitivity(.2)
                    for seq in range(start, 85):
                        expected = bytes(oracle.apply(Verbose.from_buffer_copy(raw[seq]), inputs[seq]))
                        if seq in outputs and expected != outputs[seq]:
                            return False
                    return True
                starts = [start for start in range(65, min(outputs)+1) if matches(start)]
                self.assertTrue(starts,
                                'Replacement SDK gaze does not follow the retained sensitivity')
                for peer in peers:
                    self.assertEqual(ask(peer, 'get'), [0, bits])
                # A quiet, still-owned last publication remains available to
                # registered SDK clients after the continuous freshness limit.
                time.sleep(.6)
                self.assertIsNone(replacement.poll())
                self.assertIsNone(read_live_frame('eye', directory=directory))
                for peer in peers:
                    self.assertEqual(ask(peer, 'frame')[:2], [0, 84])
                    self.assertEqual(ask(peer, 'release'), 0)
            self.assertEqual([p.name for p in readers.iterdir()], ['eye.ports'])
            self.report = {'kill_to_both_sdk_rejections_ms': rejection_ms,
                           'stale_sequence': stale.data.frame_sequence, 'retained_factor': .2,
                           'recovered_binocular_sdk_sequences': sorted(outputs),
                           'matching_filter_start_sequences': starts, 'quiet_held_sequence': 84}

    def compare_phase(self, directory, peers, raw, factor_bits):
        """Compare four consecutive publications after an acknowledged filter reset or bypass."""
        factor = struct.unpack('<d', bytes.fromhex(factor_bits))[0] if factor_bits else None
        # The operation and the sampled publication live in different processes.
        # Retry a window if scheduling puts a publication in the middle of a call.
        for _ in range(4):
            start = next_frame(directory, next_frame(directory).data.frame_sequence)
            seq = start.data.frame_sequence
            if factor_bits is not None:
                self.assertEqual(ask(peers[1], 'set ' + factor_bits), 0)
            self.assertEqual(ask(peers[0], 'get'), [0, factor_bits or double(.007)])
            if next_frame(directory).data.frame_sequence != seq:
                continue
            oracle = GazeSmoother()
            if factor is not None:
                oracle.set_sensitivity(factor)
            matched = []
            for _ in range(4):
                current = next_frame(directory, seq)
                replies = [ask(peer, 'frame') for peer in peers]
                for status, _, _ in replies:
                    self.assertEqual(status, 0)
                seq += 1
                if current.data.frame_sequence != seq or any(reply[1] != seq for reply in replies):
                    break
                measured = raw[seq]
                sdk_time = (current.published_monotonic_ns // 1_000_000) / 1000
                self.assertEqual(bytes(current.data.verbose), bytes(measured),
                                 f'SDK sensitivity changed the continuous gaze at frame {seq}')
                expected = oracle.apply(measured, sdk_time)
                for _, _, data in replies:
                    self.assertEqual(bytes.fromhex(data), bytes(expected), f'wrong gaze at frame {seq}')
                observed = Verbose.from_buffer_copy(bytes.fromhex(replies[1][2]))
                matched.append({'sequence': seq, 'raw_left_x': measured.left.direction.x,
                                'sdk_left_x': observed.left.direction.x})
            if len(matched) == 4:
                changed = [v['raw_left_x'] != v['sdk_left_x'] for v in matched]
                self.assertEqual(changed, [False, True, True, True] if oracle.enabled else [False]*4)
                return matched
        self.fail('Could not sample four consecutive SDK frames within a single control window')

    def test_compiled_clients_apply_and_reset_the_producer_filter(self):
        records = list(recording_events(200))
        raw = {seq: EyeDataV2.from_buffer_copy(frame).verbose
               for seq, (frame, _) in reference(records, 'wearable-only').items()}
        sentinel = double(-43.)
        report = {}
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            directory, readers = root / 'producer', root / 'readers'
            recording = root / 'eye.events'
            recording.write_bytes(capture(records, 'wearable-only'))
            stack.enter_context(standalone_host(directory))
            readers.mkdir(mode=0o700)
            os.link(directory / 'eye.ports', readers / 'eye.ports')
            env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
            env.update(SRANIPAL_LINUX_FRAME_DIR=str(readers), SRANIPAL_LINUX_HID_NODE='frame',
                       HOME=tmp, XDG_RUNTIME_DIR=tmp)
            peers = []
            for kind in (0, 2):
                child = subprocess.Popen([sys.executable, __file__, '--sdk-peer', str(kind)], env=env,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                stack.callback(stop_client, child)
                self.assertEqual(receive(child), kind)
                self.assertEqual(ask(child, 'get'), [-2, sentinel])
                self.assertEqual(ask(child, 'needed'), [-2, 123])
                peers.append(child)
            with replay(directory, recording, 90):
                next_frame(directory)
                for peer in peers:
                    self.assertEqual(ask(peer, 'start'), 0)
                # A second identical sub-one write must discard all filter histories.
                nan_bits = '070000000000f8ff'
                for name, bits in (('initial', None), ('smooth', double(.2)), ('reset', double(.2)),
                                   ('bypass', double(1.)), ('zero', double(0.)), ('nan', nan_bits)):
                    report[name] = self.compare_phase(directory, peers, raw, bits)
                for value in (-.1, 1.1, float('inf')):
                    self.assertEqual(ask(peers[0], 'set ' + double(value)), 1)
                self.assertEqual(ask(peers[1], 'get'), [0, nan_bits])
                self.assertEqual(ask(peers[0], 'release'), 0)
                self.assertEqual(ask(peers[1], 'get'), [0, nan_bits])
            self.assertFalse((directory / 'eye-parameters.sock').exists())
            # Module 11 still has an SDK owner. Its sensitivity belongs to that
            # camera even while the acquisition process is unavailable.
            self.assertEqual(ask(peers[1], 'get'), [0, nan_bits])
            self.assertEqual(ask(peers[1], 'set ' + double(.2)), 0)
            self.assertEqual(ask(peers[1], 'get'), [0, double(.2)])
            detached_needed = ask(peers[1], 'needed')
            self.assertEqual(detached_needed, [1023, 0])
            # A replacement producer inherits the active SDK camera setting.
            write_pupil_capture(recording)
            with replay(directory, recording, 90):
                next_frame(directory)
                self.assertEqual(ask(peers[1], 'get'), [0, double(.2)])
                seen, seq = {}, 0
                while len(seen) < len(PUPIL_CASES):
                    seq = next_frame(directory, seq).data.frame_sequence
                    group = (seq - 1) // 4
                    value = ask(peers[1], 'needed')
                    if (next_frame(directory).data.frame_sequence - 1) // 4 == group:
                        index = group % len(PUPIL_CASES)
                        self.assertEqual(value, CALIBRATION_RESULTS[index])
                        seen[str(PUPIL_CASES[index])] = value
                self.assertEqual(ask(peers[1], 'release'), 0)
                # Release stops the selector, while the connected SDK retains
                # its camera ID and can still query that camera's sensitivity.
                released_parameter = ask(peers[1], 'get')
                self.assertEqual(released_parameter, [0, double(.2)])
            self.assertEqual([p.name for p in readers.iterdir()], ['eye.ports'])
        self.report = {'phases': report, 'sdk_versions': [1, 2], 'client_files': ['eye.ports'],
                       'sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (EXE, DEFAULT_HOST, SDK)},
                       'uninitialized_status': -2, 'invalid_factor_status': 1, 'detached_camera_parameter_status': 0,
                       'new_process_restored_factor': .2, 'shared_nan_bits_little_endian': nan_bits,
                       'need_calibration_by_pupil_y': seen, 'calibration_status_after_loss': detached_needed[0],
                       'calibration_output_after_loss': detached_needed[1],
                       'parameter_after_release': released_parameter}


if __name__ == '__main__':
    if sys.argv[1:2] == ['--sdk-peer']:
        sdk_peer(int(sys.argv[2]))
    elif sys.argv[1:] == ['--report']:
        trial = StandaloneSensitivityTests('test_compiled_clients_apply_and_reset_the_producer_filter')
        trial.test_compiled_clients_apply_and_reset_the_producer_filter()
        crash = StandaloneSensitivityTests('test_crashed_replay_loses_its_camera_lease_and_registered_clients_recover')
        crash.test_crashed_replay_loses_its_camera_lease_and_registered_clients_recover()
        print(json.dumps({**trial.report, 'crash_recovery': crash.report}, indent=2))
    else:
        unittest.main()
