"""Exercise VRCFaceTracking 6.0's installed module process using a synthetic loopback parent."""
import argparse
from itertools import cycle
from contextlib import ExitStack
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.frames import EyeDataV2, LipWire, publish
from sranipal_linux.lip_shapes import LipShapeV2

MAGIC = bytes.fromhex('afec008d')
HANDSHAKE, PARTIAL = 1, 2
SUPPORTED, INIT, TEARDOWN, UPDATE, STATUS = range(200, 205)
SUPPORTED_REPLY, INIT_REPLY, UPDATE_REPLY, TEARDOWN_REPLY = range(300, 304)


def header(kind):
    return MAGIC + struct.pack('<I', kind)


def verify(module, application, *, late_face=False, late_eye=False, app_first=False,
           cancel_startup=False, wearable_host=False):
    module = module.resolve(strict=True)
    executable = (application/'VRCFaceTracking.ModuleProcess').resolve(strict=True)
    eye = EyeDataV2()
    eye.verbose.left.direction.x, eye.verbose.left.direction.y = .25, -.125
    eye.verbose.right.direction.x, eye.verbose.right.direction.y = -.375, .125
    eye.verbose.left.pupil_diameter_mm = 3.25
    eye.verbose.right.pupil_diameter_mm = 4.5
    eye.verbose.right.openness = .625
    lip = LipWire()
    # None stops that producer without unlinking its last frame, as on a crash.
    # The other channel changes throughout each outage to prove it remains live.
    # Last two columns are independent SDK validity masks (direction=2,
    # pupil diameter=4, openness=8). Keep underlying values populated even
    # when invalid, so an erroneously copied field is visible on the wire.
    targets = ((.8125, .4375, 14, 14), (.3125, .6875, 14, 0),
               (.75, None, 8, 6), (.625, None, 6, 8), (.5, .25, 0, 14),
               (None, .875, 0, 0), (None, .375, 0, 0), (.9375, .5625, 14, 14))
    if late_face:
        targets = ((.25, None, 14, 0), *targets)
    elif late_eye:
        targets = ((None, .25, 0, 0), (None, .75, 0, 0), *targets)
    elif app_first:
        targets = ((None, None, 0, 0), (.25, None, 14, 0), *targets)
    elif cancel_startup:
        targets = ((None, None, 0, 0),)
    restart_stage = len(targets)
    if wearable_host:
        # Keep publishing a changing face while the eye runtime and its TCP
        # control context go away. Only the replacement host can register eyes.
        targets += ((None, .3125, 0, 0), (None, .6875, 0, 0), (.5625, .375, 14, 14))
    invalid = float(2**32)  # VRCFaceTracking 6.0's unavailable-value sentinel.
    def masked_eye(mask, fields):
        return tuple(value if mask & bit else invalid for value,bit in zip(fields,(2,2,4,8)))

    # VRCFT 6.0 UnifiedExpressions indices for upper left/right funnel, lower
    # left/right funnel and left/right stretch. SDK inputs are varied independently.
    facial_indices = (37, 36, 39, 38, 63, 62)
    facial_inputs = (LipShapeV2.MouthUpperOverturn, LipShapeV2.MouthLowerOverturn,
                     LipShapeV2.MouthSadLeft, LipShapeV2.MouthSadRight)
    # Change one input at a time. The source remains withheld during the
    # None stages, so a returning frame must replace every stale sentinel.
    poses = ((.03125, .125, .21875, .3125), (.75, .125, .21875, .3125),
             (.75, .875, .21875, .3125), (.75, .875, .625, .3125),
             (.75, .875, .625, .5))
    active_poses = cycle(poses)
    facial_poses = [next(active_poses) if jaw is not None else None for _, jaw, _, _ in targets]

    last_facial = None
    stage = 0
    initialized = False
    peer = None
    with tempfile.TemporaryDirectory(prefix='sranipal-vrcft-') as directory, socket.socket(
        socket.AF_INET, socket.SOCK_DGRAM
    ) as parent, tempfile.TemporaryFile() as log, ExitStack() as resources:
        parent.bind(('127.0.0.1', 0))
        parent.settimeout(.05)
        env = {k:v for k,v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(HOME=directory, XDG_CONFIG_HOME=directory, XDG_DATA_HOME=directory,
                   SRANIPAL_LINUX_USER_CONFIG=str(Path(__file__).resolve().parents[1] /
                                                  'fixtures/enrolled/sranipal-linux/SRanipalConfig.ini'),
                   XDG_CACHE_HOME=directory, XDG_RUNTIME_DIR=directory,
                   SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_HID_NODE='frame', SENTRY_DSN='')
        if wearable_host:
            from sranipal_linux.runtime_host import RuntimeHost
            resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory))
            service = SimpleNamespace(state=SimpleNamespace(value='streaming'),
                                      runtime=SimpleNamespace(association='wearable-only'))
            def start_eye_host():
                runtime = RuntimeHost(service, external_face=True, announce=True)
                runtime.start(0,0)
                resources.callback(runtime.close)
                return runtime
            host = start_eye_host()
        command = [executable,'--module-path',module,'--port',str(parent.getsockname()[1]),
                   '--parent-pid',str(os.getpid())]
        def send(kind, payload=b''):
            parent.sendto(header(kind)+payload,peer)
        with subprocess.Popen(command, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                              stdout=log, stderr=subprocess.STDOUT) as child:
            try:
                deadline = time.monotonic()+15
                next_frame = 0.
                while time.monotonic()<deadline:
                    if stage<len(targets) and time.monotonic()>=next_frame:
                        openness, jaw, left_mask, right_mask = targets[stage]
                        if openness is not None:
                            eye.verbose.left.openness = openness
                            eye.verbose.left.validity = left_mask
                            eye.verbose.right.validity = right_mask
                            eye.frame_sequence += 1
                            publish(eye,directory=directory,eye_aux=bytes(eye.verbose) if wearable_host else None)
                        if jaw is not None:
                            lip.weights[LipShapeV2.JawRight] = jaw
                            for slot, weight in zip(facial_inputs, facial_poses[stage]):
                                lip.weights[slot] = weight
                            lip.frame += 1
                            publish(lip,directory=directory)
                        next_frame=time.monotonic()+.02
                    try:
                        packet,sender=parent.recvfrom(65535)
                    except TimeoutError:
                        if child.poll() is not None:break
                        continue
                    if len(packet)<8 or packet[:4]!=MAGIC or (peer and peer!=sender):
                        continue
                    kind,=struct.unpack_from('<I',packet,4)
                    body=packet[8:]
                    if kind==HANDSHAKE and peer is None:
                        if len(body)<13 or body[13:]!=os.fsencode(module) or struct.unpack_from('<I',body,5)[0]!=child.pid:
                            continue
                        peer=sender
                        send(HANDSHAKE,body)
                        send(SUPPORTED)
                    elif peer is None:
                        continue
                    elif kind==SUPPORTED_REPLY:
                        if body!=b'\x03':raise AssertionError('Module did not advertise both channels')
                        send(INIT,b'\x03')
                    elif kind==PARTIAL:
                        # The init reply includes large static icons. The channel
                        # bits precede them in fragment zero. Image data is unused.
                        if body[:4]!=bytes(4) or body[8:16]!=header(INIT_REPLY):continue
                        if body[16:17]!=b'\x03':raise AssertionError('Module failed to initialize both channels')
                        initialized=True
                        send(STATUS,struct.pack('<I2B',1,1,1))
                        send(UPDATE)
                    elif kind==UPDATE_REPLY and initialized and stage<len(targets):
                        # 6.0's contiguous update payload: four-byte size, then unified data.
                        if len(body)!=424 or struct.unpack_from('<I',body)[0]!=420:
                            raise AssertionError('Unexpected unified tracking packet layout')
                        left = struct.unpack_from('<4f',body,12)
                        right = struct.unpack_from('<4f',body,28)
                        jaw_value, = struct.unpack_from('<f',body,160)
                        openness, jaw, left_mask, right_mask = targets[stage]
                        expected_left = masked_eye(left_mask,(-.25,-.125,3.25,openness))
                        expected_right = masked_eye(right_mask,(.375,.125,4.5,.625))
                        expected_jaw = invalid if jaw is None else jaw
                        last_facial = tuple(struct.unpack_from('<f', body, 68 + 4*i)[0] for i in facial_indices)
                        if jaw is None:
                            expected_facial = (invalid,) * 6
                        else:
                            upper, lower, sad_left, sad_right = facial_poses[stage]
                            expected_facial = (upper, upper, lower, lower, sad_left, sad_right)
                        if (left,right,jaw_value,last_facial)==(expected_left,expected_right,expected_jaw,expected_facial):
                            stage+=1
                            next_frame=0.
                            if wearable_host:
                                if stage == restart_stage:
                                    if host.context_count != 1:
                                        raise AssertionError('Module was not registered on the original eye host')
                                    host.close()
                                    (Path(directory)/'eye.frame').unlink(missing_ok=True)
                                elif stage == restart_stage + 2:
                                    host = start_eye_host()
                                elif stage == len(targets) and host.context_count != 1:
                                    raise AssertionError('Gaze returned without registration on the new eye host')
                        send(TEARDOWN if stage==len(targets) else UPDATE)
                    elif kind==TEARDOWN_REPLY and stage==len(targets):
                        if cancel_startup:
                            print('PASS module process acknowledged teardown without either producer starting')
                            return
                        print('PASS module process delivered both channels, invalidated each stale producer independently, recovered both, and acknowledged teardown')
                        print('PASS upper and lower lip funnels and left and right mouth stretch remained independent through loss and recovery')
                        if wearable_host:
                            print('PASS changing facial output during eye-host loss and registered eye tracking on its replacement')
                        return
                log.seek(max(0,log.seek(0,os.SEEK_END)-2048))
                detail=log.read().decode(errors='replace')
                raise RuntimeError(f'Module process trial ended at update {stage} (exit {child.poll()}, last funnels/stretch {last_facial})\n{detail}')
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:child.wait(timeout=3)
                    except subprocess.TimeoutExpired:child.kill();child.wait()


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('module',type=Path)
    cli.add_argument('application',type=Path)
    cli.add_argument('--wearable-host',action='store_true',help='Run the managed module against a discoverable wearable-only eye host and an independent face producer')
    startup = cli.add_mutually_exclusive_group()
    startup.add_argument('--late-face',action='store_true',help='Withhold facial data until the first eye-only IPC update')
    startup.add_argument('--late-eye',action='store_true',help='Withhold eye data until two changing jaw updates reach the parent')
    startup.add_argument('--app-first',action='store_true',help='Start the app before either producer and verify both channels become active')
    startup.add_argument('--cancel-startup',action='store_true',help='Tear down the module while both producers are unavailable')
    args=cli.parse_args()
    if args.cancel_startup and args.wearable_host:
        cli.error('--cancel-startup requires both producers to remain unavailable')
    verify(args.module,args.application,late_face=args.late_face,late_eye=args.late_eye,app_first=args.app_first,
           cancel_startup=args.cancel_startup,wearable_host=args.wearable_host)
