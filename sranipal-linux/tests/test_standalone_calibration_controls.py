"""Drive device calibration through the standalone host from a ports-only Linux SDK client."""
from contextlib import ExitStack
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS
from sranipal_linux.frames import EyeDataV2
from sranipal_linux.tobii_commands import (
    calibration_point, calibration_point_from_htc, lens_configuration, lens_vectors_from_ipd,
)
from sranipal_linux.tobii_protocol import decode_service_message
from test_native_launch_calibration import SimulatedCalibrationTracker
from test_standalone_sdk_clients import DEFAULT_HOST, SDK, ask, publish_pair, receive, standalone_host, stop_client


@enrolled_eye_sdk
def sdk_client():
    sdk = C.CDLL(str(SDK))
    sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
    sdk.Release.argtypes = [C.c_int32]
    sdk.EyeCalibration_Initial.argtypes = [C.POINTER(C.c_int32)]
    sdk.EyeCalibration_Release.argtypes = [C.c_int32]
    sdk.EyeCalibration_SendCommand.argtypes = [C.c_int32, C.c_int32, C.c_void_p, C.c_int32]
    sdk.EyeCalibration_GetLastCommandError.argtypes = [C.c_int32, C.POINTER(C.c_int32)]
    sdk.EyeCalibration_GetLastCommandError.restype = C.c_uint8
    print(json.dumps('ready'), flush=True)
    for line in sys.stdin:
        op, *args = line.split()
        if op == 'start':
            reply = sdk.Initial(2, None)
        elif op == 'gaze':
            frame = EyeDataV2()
            status = sdk.GetEyeData_v2(C.byref(frame))
            reply = [status, frame.frame_sequence, frame.verbose.left.direction.x]
        elif op == 'acquire':
            handle = C.c_int32(-33)
            reply = [sdk.EyeCalibration_Initial(C.byref(handle)), handle.value]
        elif op == 'release':
            reply = sdk.EyeCalibration_Release(int(args[0]))
        elif op == 'result':
            error = C.c_int32(-44)
            reply = [sdk.EyeCalibration_GetLastCommandError(int(args[0]), C.byref(error)), error.value]
        elif op == 'send':
            handle, command, *point = args
            values = (C.c_float * len(point))(*map(float, point)) if point else None
            reply = sdk.EyeCalibration_SendCommand(int(handle), int(command), values, C.sizeof(values) if point else 0)
        elif op == 'close':
            reply = sdk.Release(2)
        else:
            raise ValueError(op)
        print(json.dumps(reply), flush=True)


@unittest.skipUnless(DEFAULT_HOST.is_file() and SDK.is_file(), 'Build the native host and Linux SDK')
class StandaloneCalibrationTests(unittest.TestCase):
    def test_commands_reach_the_tracking_device_and_return_its_result(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as owned:
            frames = Path(tmp) / 'frames'
            sdk_dir = Path(tmp) / 'reader'
            sdk_dir.mkdir(mode=0o700)
            owned.enter_context(standalone_host(frames))
            os.link(frames / 'eye.ports', sdk_dir / 'eye.ports')
            env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
            env.update(HOME=tmp, XDG_RUNTIME_DIR=tmp, SRANIPAL_LINUX_FRAME_DIR=str(sdk_dir),
                       SRANIPAL_LINUX_EYE_ENABLED='1', SRANIPAL_LINUX_HID_NODE='frame')
            peer = subprocess.Popen([sys.executable, __file__, '--client'], env=env,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            owned.callback(stop_client, peer)
            self.assertEqual(receive(peer), 'ready')
            publish_pair(frames, 88, .5)
            self.assertEqual(ask(peer, 'start'), 0)
            self.assertEqual(ask(peer, 'acquire'), [1025, -33])
            tracker = SimulatedCalibrationTracker(self)
            owned.enter_context(tracker.service)
            tracker.start()
            tracker.service.enable_calibration_api(directory=frames, no_local_profile=True)
            status, handle = ask(peer, 'acquire')
            self.assertEqual(status, 0)
            self.assertGreater(handle, 0)
            self.assertEqual(ask(peer, 'acquire'), [1017, -33])
            self.assertEqual(ask(peer, f'release {handle - 1}'), 1025)
            self.assertEqual(ask(peer, f'result {handle}'), [0, 13])
            first_write = len(tracker.transport.writes)
            trials = [(7, (.0625,), 1470, 0), (8, (), 1010, 0), (9, (), 1060, 0),
                      (10, WINDOWS_FIVE_TARGETS[0], 1031, 0x20000508)]
            trials += [(10, target, 1031, 0) for target in WINDOWS_FIVE_TARGETS]
            trials += [(11, (), 1070, 0), (12, (), 1020, 0)]
            commands = []
            for cmd, values, opcode, raw in trials:
                payload = ' '.join(map(str, values))
                self.assertEqual(ask(peer, f'send {handle} {cmd} {payload}'), 0)
                self.assertEqual(ask(peer, f'result {handle}'), [0, 13])
                tracker.step()
                request = tracker.session.calibration.pending
                self.assertIsNotNone(request)
                self.assertEqual(request.command.opcode, opcode)
                tracker.respond(opcode, status=raw)
                result = ask(peer, f'result {handle}')
                self.assertEqual(result, [1, 1026 if raw else 0])
                self.assertEqual(ask(peer, f'result {handle}'), [0, 13])
                commands.append([cmd, opcode, raw, result[1]])
            self.assertEqual(tracker.session.calibration.state.value, 'idle')
            writes = tracker.transport.writes[first_write:]
            messages = [decode_service_message(wire[8:], backend='python') for wire in writes]
            self.assertEqual([m.opcode for m in messages], [t[2] for t in trials])
            self.assertEqual(messages[0].payload, lens_configuration(
                1, *lens_vectors_from_ipd(.0625, backend='python'), backend='python').payload)
            for m, (_, v, _, _) in zip(messages, trials, strict=True):
                if m.opcode == 1031:
                    self.assertEqual(m.payload, calibration_point(
                        1, calibration_point_from_htc(v, backend='python'), backend='python').payload)
            self.assertEqual(ask(peer, f'release {handle}'), 0)
            self.assertEqual(ask(peer, f'release {handle}'), -2)
            second_status, new_handle = ask(peer, 'acquire')
            self.assertEqual(second_status, 0)
            self.assertGreater(new_handle, handle)
            self.assertEqual(ask(peer, f'release {handle}'), 1025)
            self.assertEqual(ask(peer, f'release {new_handle}'), 0)
            tracker.stop()
            self.assertEqual(ask(peer, 'acquire'), [1025, -33])
            self.assertEqual(ask(peer, 'close'), 0)
            self.assertEqual([f.name for f in sdk_dir.iterdir()], ['eye.ports'])
            self.report = dict(commands=commands, transfer_sha256=hashlib.sha256(b''.join(writes)).hexdigest(),
                               ports_only_client=True, collected_targets=5, stale_handle_rejected=True,
                               consumed_result=[0, 13], producer_offline=[1025, -33],
                               sdk_sha256=hashlib.sha256(SDK.read_bytes()).hexdigest(),
                               host_sha256=hashlib.sha256(DEFAULT_HOST.read_bytes()).hexdigest())


if __name__ == '__main__':
    if sys.argv[1:] == ['--client']:
        sdk_client()
    elif sys.argv[1:] == ['--report']:
        test = StandaloneCalibrationTests()
        test.test_commands_reach_the_tracking_device_and_return_its_result()
        print(json.dumps(test.report, indent=2))
    else:
        unittest.main()
