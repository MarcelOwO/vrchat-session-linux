"""Use two independent compiled SDK processes with no access through their frame directory."""
from contextlib import ExitStack
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from enrolled_sdk import enrolled_eye_sdk
from sranipal_linux.frames import EyeDataV2, LipDataV2, LipWire, publish


ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / 'build/native/libSRanipal.so'
with patch.object(sys, 'path', [str(ROOT / 'tools'), *sys.path]):
    from standalone_host_process import DEFAULT_HOST, standalone_host


def publish_pair(root, sequence, weight):
    eye = EyeDataV2(frame_sequence=sequence, timestamp=sequence * 8)
    eye.verbose.left.validity = eye.verbose.right.validity = 8
    eye.verbose.left.openness = eye.verbose.right.openness = 0.75
    values = [0.0] * 30
    values[2:4] = (0.75, 0.75)
    aux = bytes(eye.verbose) + struct.pack('<6f', *values[:6]) + bytes(20000) + struct.pack('<30f', *values)
    lip = LipWire(frame=sequence, time=sequence * 8)
    lip.weights[0] = weight
    publish(eye, root, eye_aux=aux)
    publish(lip, root, preview=bytes(320000))


@enrolled_eye_sdk
def sdk_client():
    sdk = C.CDLL(str(SDK))
    sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
    sdk.Release.argtypes = [C.c_int32]
    sdk.GetStatus.argtypes = [C.c_int32, C.POINTER(C.c_int32)]
    sdk.GetEyeData_v2.argtypes = [C.POINTER(EyeDataV2)]
    sdk.GetLipData_v2.argtypes = [C.POINTER(LipDataV2)]

    # SREyeParameter is a struct containing exactly one double.
    class GazeParameter(C.Structure):
        _fields_ = [('sensitivity', C.c_double)]

    sdk.GetEyeParameter.argtypes = [C.POINTER(GazeParameter)]
    sdk.EyeCalibration_Initial.argtypes = [C.POINTER(C.c_int32)]
    sdk.IsUserNeedCalibration.argtypes = [C.POINTER(C.c_uint8)]
    print(json.dumps({'loaded': True}), flush=True)
    for command in sys.stdin:
        action = command.rstrip()
        if action == 'connect':
            reply = sdk.CreateRuntimeConnection()
        elif action == 'initialize':
            reply = [sdk.Initial(kind, None) for kind in (2, 3)]
        elif action == 'sample':
            eye = EyeDataV2(frame_sequence=-33)
            lip = LipDataV2(frame=-44)
            lip.weights[0] = -0.5
            eye_status = sdk.GetEyeData_v2(C.byref(eye))
            lip_status = sdk.GetLipData_v2(C.byref(lip))
            reply = [eye_status, eye.frame_sequence, lip_status, lip.frame, lip.weights[0]]
        elif action == 'status':
            reply = []
            for family in (0, 1):
                state = C.c_int32(-55)
                reply.append([sdk.GetStatus(family, C.byref(state)), state.value])
        elif action == 'controls':
            gaze, handle, needed = GazeParameter(0.75), C.c_int32(-67), C.c_uint8(115)
            reply = [[sdk.GetEyeParameter(C.byref(gaze)), gaze.sensitivity],
                     [sdk.EyeCalibration_Initial(C.byref(handle)), handle.value],
                     [sdk.IsUserNeedCalibration(C.byref(needed)), needed.value]]
        elif action == 'release':
            reply = [sdk.Release(kind) for kind in (2, 3)]
        else:
            raise ValueError(f'Unrecognized client action: {action!r}')
        print(json.dumps(reply), flush=True)


def stop_client(child):
    if child.poll() is None:
        child.kill()
    child.communicate(timeout=4)


def receive(child):
    if not select.select([child.stdout], [], [], 8)[0]:
        raise TimeoutError('SDK peer response timed out')
    message = child.stdout.readline()
    if not message:
        raise RuntimeError(f'SDK peer closed stdout (status {child.poll()})')
    return json.loads(message)


def ask(child, action):
    child.stdin.write(action + '\n')
    child.stdin.flush()
    return receive(child)


def run():
    check = unittest.TestCase()
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as resources:
        root = Path(tmp)
        frames = root / 'producer'
        _, ports = resources.enter_context(standalone_host(frames))
        readers = root / 'sdk'
        readers.mkdir(mode=0o700)
        # The Linux SDK can fall back to direct file reads. Its directory has
        # only the discovery record, with the running server's actual lock.
        os.link(frames / 'eye.ports', readers / 'eye.ports')
        env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(SRANIPAL_LINUX_FRAME_DIR=str(readers), SRANIPAL_LINUX_HID_NODE='frame',
                   XDG_RUNTIME_DIR=tmp, HOME=tmp)
        peers = []
        for _ in range(2):
            child = subprocess.Popen([sys.executable, __file__, '--client'], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            resources.callback(stop_client, child)
            check.assertEqual(receive(child), {'loaded': True})
            peers.append(child)
        first, second = peers
        cold_connect = ask(first, 'connect')
        check.assertEqual(cold_connect, -2)
        before = []
        for child in peers:
            publish_pair(frames, 87, .25)
            check.assertEqual(ask(child, 'initialize'), [0, 0])
            before.append(ask(child, 'sample'))
        check.assertEqual(before, [[0, 87, 0, 87, .25]] * 2)
        check.assertEqual(ask(second, 'release'), [0, 0])
        second.stdin.close()
        second.stdin = None
        check.assertEqual(second.wait(timeout=4), 0)
        publish_pair(frames, 88, .5)
        surviving = ask(first, 'sample')
        check.assertEqual(surviving, [0, 88, 0, 88, .5])
        check.assertEqual(ask(first, 'status'), [[0, 2], [0, 2]])
        controls = ask(first, 'controls')
        # The host fills failed property replies with zero. The calibration
        # handle is assigned only on successful EyeCalibration_Initial.
        check.assertEqual(controls, [[13, 0.0], [1025, -67], [1023, 0]])
        (frames / 'eye.frame').unlink()
        (frames / 'lip.frame').unlink()
        disconnected = ask(first, 'sample')
        check.assertEqual(disconnected, [13, -33, 13, -44, -.5])
        offline_status = ask(first, 'status')
        check.assertEqual(offline_status, [[0, 0], [0, 0]])
        publish_pair(frames, 1, .875)
        recovered = ask(first, 'sample')
        check.assertEqual(recovered, [0, 1, 0, 1, .875])
        check.assertEqual(ask(first, 'status'), [[0, 2], [0, 2]])
        check.assertEqual(ask(first, 'release'), [0, 0])
        first.stdin.close()
        first.stdin = None
        check.assertEqual(first.wait(timeout=4), 0)
        check.assertEqual(sorted(p.name for p in readers.iterdir()), ['eye.ports'])
        return {'peers': len(peers), 'host_sha256': hashlib.sha256(DEFAULT_HOST.read_bytes()).hexdigest(),
                'compiled_sdk_sha256': hashlib.sha256(SDK.read_bytes()).hexdigest(),
                'cold_registration_status': cold_connect, 'discovery_record_ports': list(ports),
                'sdk_frame_files_visible': False, 'before_release': before,
                'surviving_client': surviving, 'controls_status_and_output': controls,
                'disconnected_client': disconnected, 'disconnected_status': offline_status,
                'recovered_without_reinitialization': recovered, 'release': [0, 0]}


@unittest.skipUnless(SDK.is_file() and DEFAULT_HOST.is_file(), 'Build the Linux SDK and standalone Rust host')
class StandaloneSdkClientsTests(unittest.TestCase):
    def test_shared_native_clients_keep_reading_on_release_and_recover_with_existing_handles(self):
        run()


if __name__ == '__main__':
    if sys.argv[1:] == ['--client']:
        sdk_client()
    elif sys.argv[1:] == ['--report']:
        print(json.dumps(run(), indent=2))
    else:
        unittest.main()
