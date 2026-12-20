"""Read the installed VRCFaceTracking 6.0 module process during a headset trial."""
from collections import deque
from ctypes import c_float
import math
from operator import itemgetter
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time

from sranipal_linux.lip_shapes import LipShapeV2
from sranipal_linux.live_readout import DEFAULT_MAX_AGE_NS


_MAGIC = bytes.fromhex('afec008d')
HANDSHAKE, PARTIAL = 1, 2
SUPPORTED, INIT, TEARDOWN, UPDATE, STATUS = range(200, 205)
SUPPORTED_REPLY, INIT_REPLY, UPDATE_REPLY, TEARDOWN_REPLY = range(300, 304)
_INVALID = float(2**32)


def _header(kind):
    return _MAGIC + struct.pack('<I', kind)


def _mapped_eye(eye):
    return tuple(value if eye.validity & bit else _INVALID for value, bit in
                 ((-eye.direction.x,2), (eye.direction.y,2), (eye.pupil_diameter_mm,4), (eye.openness,8)))


class ModuleTrial:
    """Run one VRCFaceTracking channel and match its updates to fresh SDK samples."""
    def __init__(self, module, application):
        self.module = Path(module).resolve(strict=True)
        self.executable = (Path(application) / 'VRCFaceTracking.ModuleProcess').resolve(strict=True)
        self.child = self.parent = self.log = self.peer = None
        self.initialized = self.teardown = False
        self.updates = self.matches = 0
        self.latest_samples = {}
        self.movement_min = self.movement_max = None
        self.error = None

    def start(self, directory):
        self.parent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.parent.bind(('127.0.0.1',0))
        self.parent.setblocking(False)
        self.log = tempfile.TemporaryFile()
        env = {k:v for k,v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(HOME=directory, XDG_CONFIG_HOME=directory, XDG_CACHE_HOME=directory,
                   XDG_DATA_HOME=directory, XDG_RUNTIME_DIR=directory, SRANIPAL_LINUX_FRAME_DIR=directory,
                   SRANIPAL_LINUX_HID_NODE='frame', SENTRY_DSN='')
        self.child = subprocess.Popen([self.executable,'--module-path',self.module,'--port',
                                       str(self.parent.getsockname()[1]),'--parent-pid',str(os.getpid())],
                                      stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
                                      cwd=directory, env=env)

    def _send(self, kind, payload=b''):
        self.parent.sendto(_header(kind) + payload, self.peer)

    def poll(self, *, stopping=False):
        cutoff = time.monotonic_ns() - DEFAULT_MAX_AGE_NS
        self.expire_samples(cutoff)
        for _ in range(32):
            try:
                packet, sender = self.parent.recvfrom(65535)
            except BlockingIOError:
                break
            if len(packet) < 8 or packet[:4] != _MAGIC or (self.peer and sender != self.peer):
                continue
            kind, = struct.unpack_from('<I',packet,4)
            body = packet[8:]
            if kind == HANDSHAKE and self.peer is None:
                if len(body) < 13 or body[13:] != os.fsencode(self.module) or struct.unpack_from('<I',body,5)[0] != self.child.pid:
                    continue
                self.peer = sender
                self._send(HANDSHAKE,body)
                self._send(SUPPORTED)
            elif self.peer is None:
                continue
            elif kind == TEARDOWN_REPLY and stopping:
                self.teardown = True
            elif stopping:
                continue
            elif kind == SUPPORTED_REPLY:
                if len(body) != 1 or body[0] & self.channel_mask != self.channel_mask:
                    raise ValueError(f'VRCFaceTracking module did not advertise {self.channel} support')
                self._send(INIT,bytes([self.channel_mask]))
            elif kind == PARTIAL and body[:4] == bytes(4) and body[8:16] == _header(INIT_REPLY):
                if body[16:17] != bytes([self.channel_mask]):
                    raise ValueError(f'VRCFaceTracking module did not initialize the {self.channel} channel')
                self.initialized = True
                self._send(STATUS,struct.pack('<I2B',1,bool(self.channel_mask & 1),bool(self.channel_mask & 2)))
                self._send(UPDATE)
            elif kind == UPDATE_REPLY and self.initialized:
                if len(body) != 424 or struct.unpack_from('<I',body)[0] != 420:
                    raise ValueError('Unexpected VRCFaceTracking unified data layout')
                self.updates += 1
                self.match_update(body)
                self._send(UPDATE)
        if self.child.poll() is not None and not (stopping and self.teardown):
            raise RuntimeError(f'VRCFaceTracking module process exited with {self.child.returncode}')

    def expire_samples(self, cutoff):
        self.latest_samples = {key: stamp for key,stamp in self.latest_samples.items() if stamp >= cutoff}

    def match_update(self, body):
        values, movement = self.read_update(body)
        if values in self.latest_samples and all(math.isfinite(v) and v != _INVALID for v in movement):
            self.matches += 1
            self.movement_min = list(map(min,self.movement_min,movement)) if self.movement_min else list(movement)
            self.movement_max = list(map(max,self.movement_max,movement)) if self.movement_max else list(movement)

    def close(self):
        try:
            if self.child is not None and self.peer and self.child.poll() is None:
                self._send(TEARDOWN)
                deadline = time.monotonic() + 1.
                while not self.teardown and time.monotonic() < deadline:
                    self.poll(stopping=True)
                    time.sleep(.005)
        except (ValueError, RuntimeError, OSError) as error:
            self.error = self.error or str(error)
        finally:
            if self.child is not None and self.child.poll() is None:
                self.child.terminate()
                try:self.child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait()
            if self.parent is not None:self.parent.close()
            if self.log is not None:self.log.close()

    def report(self):
        span = max((b-a for a,b in zip(self.movement_min or (),self.movement_max or ())),default=0.)
        result = dict(initialized=self.initialized, unified_updates=self.updates,
                      teardown_acknowledged=self.teardown, error=self.error,
                      passed=self.initialized and self.matches >= 2 and span > .01 and self.teardown and self.error is None)
        result[self.match_key] = self.matches
        result[self.span_key] = span
        return result


class BilateralHalfOpen:
    """Match distinct SDK identities to bilateral half-open module replies."""
    max_gap_ns = 100_000_000
    required_ns = 500_000_000

    @staticmethod
    def in_range(values):
        return .3 < values[3] < .7 and .3 < values[7] < .7

    def __init__(self):
        self.samples = deque()
        self.last_sdk = self.last_source = self.last_stamp = None
        self.last_credited = self.last_values = None
        self.start = self.last = None
        self.frames = self.longest_ns = self.longest_frames = 0

    def missing(self):
        self.samples.clear()
        self.start = self.last = None
        self.last_source = None

    def observe(self, frame, values):
        data = frame.data
        identity = (data.frame_sequence, data.timestamp)
        stamp = frame.published_monotonic_ns
        source = (getattr(frame, 'wearable_only', False), getattr(frame, 'auxiliary_present', False))
        if self.last_source == source and identity == self.last_sdk:
            # Rewriting the same SDK record gives the file a new publication time.
            return
        if self.last_sdk is not None and (self.last_source != source or stamp <= self.last_stamp or
                stamp - self.last_stamp > DEFAULT_MAX_AGE_NS or
                not 0 < (identity[0] - self.last_sdk[0]) % (1 << 32) < (1 << 31)):
            self.missing()
            self.last_values = self.last_credited = None
            self.longest_ns = self.longest_frames = 0
        self.last_source, self.last_sdk, self.last_stamp = source, identity, stamp
        if not self.in_range(values):
            self.samples.clear()
            self.start = self.last = None
            return
        self.expire(stamp - DEFAULT_MAX_AGE_NS)
        self.samples.append((stamp, values))

    def expire(self, cutoff):
        while self.samples and self.samples[0][0] < cutoff:
            self.samples.popleft()

    def receive(self, values, now):
        if not self.in_range(values):
            self.start = self.last = None
            return
        # The unified packet contains no sequence. Two fresh SDK identities with
        # identical projections cannot distinguish a new read from a replay.
        matches = [stamp for stamp, vector in self.samples
                   if vector == values and 0 <= now - stamp <= DEFAULT_MAX_AGE_NS]
        if len(matches) != 1 or now - matches[0] > self.max_gap_ns:
            return
        stamp = matches[0]
        if self.last_credited is not None and (stamp <= self.last_credited or values == self.last_values):
            return
        self.last_credited, self.last_values = stamp, values
        if (self.last is None or not 0 < now - self.last[0] <= self.max_gap_ns or
                stamp - self.last[1] > self.max_gap_ns):
            self.start = (now, stamp)
            self.frames = 0
        self.last = (now, stamp)
        self.frames += 1
        # Rapidly dequeuing delayed replies cannot stand in for time spent holding.
        duration = min(now - self.start[0], stamp - self.start[1])
        if (duration, self.frames) > (self.longest_ns, self.longest_frames):
            self.longest_ns, self.longest_frames = duration, self.frames

    def report(self):
        return {'passed': self.longest_ns >= self.required_ns, 'longest_hold_ms': self.longest_ns / 1e6,
                'distinct_frames_in_longest_hold': self.longest_frames}


class ModuleEyeTrial(ModuleTrial):
    channel = 'eye'
    channel_mask = 1
    match_key = 'matching_binocular_updates'
    span_key = 'matched_gaze_component_span'

    def __init__(self, module, application):
        super().__init__(module, application)
        self.intermediate_openness = {'left': 0, 'right': 0}
        self.wink_updates = {'left': 0, 'right': 0}
        self.half_open = BilateralHalfOpen()

    def expire_samples(self, cutoff):
        super().expire_samples(cutoff)
        self.half_open.expire(cutoff)

    def match_update(self, body):
        values, _ = self.read_update(body)
        self.half_open.receive(values, time.monotonic_ns())
        if values in self.latest_samples:
            # Eyelids can remain valid during gaze loss. Match every output
            # field to the recent SDK sample without requiring valid gaze here.
            for side, index in (('left', 3), ('right', 7)):
                if .3 < values[index] < .7:
                    self.intermediate_openness[side] += 1
                other_index = 7 if side == 'left' else 3
                if 0 <= values[index] <= .3 and .7 <= values[other_index] <= 1:
                    self.wink_updates[side] += 1
        super().match_update(body)

    def report(self):
        result = super().report()
        result['matched_intermediate_openness_updates'] = self.intermediate_openness.copy()
        result['matched_wink_updates'] = self.wink_updates.copy()
        result['matched_bilateral_half_open'] = self.half_open.report()
        return result

    def observe(self, frame):
        if frame is None:
            self.half_open.missing()
            self.latest_samples.clear()
            return
        values = self.sdk_values(frame.data)
        self.latest_samples[values] = frame.published_monotonic_ns
        self.half_open.observe(frame, values)

    @staticmethod
    def sdk_values(data):
        return _mapped_eye(data.verbose.left) + _mapped_eye(data.verbose.right)

    @staticmethod
    def read_update(body):
        values = struct.unpack_from('<8f',body,12)
        return values, (values[0],values[1],values[4],values[5])


def _difference(first, second):
    return lambda weights: c_float(weights[first] - weights[second]).value


def _jaw_open(weights):
    return c_float(weights[LipShapeV2.JawOpen] + weights[LipShapeV2.MouthApeShape]).value


def _tongue_out(weights):
    total = c_float(weights[LipShapeV2.TongueLongStep1] + weights[LipShapeV2.TongueLongStep2]).value
    return c_float(total / 2).value


# Every slot written by SRanipalTrackingInterface.UpdateMouthExpressions, indexed
# by VRCFaceTracking 6.0 UnifiedExpressions. Keep the historical first eight in order.
_LIP_OUTPUTS = (
    ('JawOpen', 22, _jaw_open),
    ('JawRight', 23, itemgetter(LipShapeV2.JawRight)),
    ('JawLeft', 24, itemgetter(LipShapeV2.JawLeft)),
    ('JawForward', 25, itemgetter(LipShapeV2.JawForward)),
    ('MouthClosed', 29, itemgetter(LipShapeV2.MouthApeShape)),
    ('CheekPuffRight', 18, itemgetter(LipShapeV2.CheekPuffRight)),
    ('CheekPuffLeft', 19, itemgetter(LipShapeV2.CheekPuffLeft)),
    ('TongueOut', 72, _tongue_out),
    ('MouthUpperUpRight', 44, _difference(LipShapeV2.MouthUpperUpRight, LipShapeV2.MouthUpperOverturn)),
    ('MouthUpperDeepenRight', 46, _difference(LipShapeV2.MouthUpperUpRight, LipShapeV2.MouthUpperOverturn)),
    ('MouthUpperUpLeft', 45, _difference(LipShapeV2.MouthUpperUpLeft, LipShapeV2.MouthUpperOverturn)),
    ('MouthUpperDeepenLeft', 47, _difference(LipShapeV2.MouthUpperUpLeft, LipShapeV2.MouthUpperOverturn)),
    ('MouthLowerDownLeft', 51, _difference(LipShapeV2.MouthLowerDownLeft, LipShapeV2.MouthLowerOverturn)),
    ('MouthLowerDownRight', 50, _difference(LipShapeV2.MouthLowerDownRight, LipShapeV2.MouthLowerOverturn)),
    ('LipPuckerUpperLeft', 41, itemgetter(LipShapeV2.MouthPout)),
    ('LipPuckerLowerLeft', 43, itemgetter(LipShapeV2.MouthPout)),
    ('LipPuckerUpperRight', 40, itemgetter(LipShapeV2.MouthPout)),
    ('LipPuckerLowerRight', 42, itemgetter(LipShapeV2.MouthPout)),
    ('LipFunnelUpperLeft', 37, itemgetter(LipShapeV2.MouthUpperOverturn)),
    ('LipFunnelUpperRight', 36, itemgetter(LipShapeV2.MouthUpperOverturn)),
    ('LipFunnelLowerLeft', 39, itemgetter(LipShapeV2.MouthLowerOverturn)),
    ('LipFunnelLowerRight', 38, itemgetter(LipShapeV2.MouthLowerOverturn)),
    ('LipSuckUpperLeft', 31, itemgetter(LipShapeV2.MouthUpperInside)),
    ('LipSuckUpperRight', 30, itemgetter(LipShapeV2.MouthUpperInside)),
    ('LipSuckLowerLeft', 33, itemgetter(LipShapeV2.MouthLowerInside)),
    ('LipSuckLowerRight', 32, itemgetter(LipShapeV2.MouthLowerInside)),
    ('MouthUpperLeft', 53, itemgetter(LipShapeV2.MouthUpperLeft)),
    ('MouthUpperRight', 52, itemgetter(LipShapeV2.MouthUpperRight)),
    ('MouthLowerLeft', 55, itemgetter(LipShapeV2.MouthLowerLeft)),
    ('MouthLowerRight', 54, itemgetter(LipShapeV2.MouthLowerRight)),
    ('MouthCornerPullLeft', 57, itemgetter(LipShapeV2.MouthSmileLeft)),
    ('MouthCornerPullRight', 56, itemgetter(LipShapeV2.MouthSmileRight)),
    ('MouthCornerSlantLeft', 59, itemgetter(LipShapeV2.MouthSmileLeft)),
    ('MouthCornerSlantRight', 58, itemgetter(LipShapeV2.MouthSmileRight)),
    ('MouthFrownLeft', 61, itemgetter(LipShapeV2.MouthSadLeft)),
    ('MouthFrownRight', 60, itemgetter(LipShapeV2.MouthSadRight)),
    ('MouthRaiserUpper', 66, _difference(LipShapeV2.MouthLowerOverlay, LipShapeV2.MouthUpperInside)),
    ('MouthRaiserLower', 67, itemgetter(LipShapeV2.MouthLowerOverlay)),
    ('CheekSuckLeft', 21, itemgetter(LipShapeV2.CheekSuck)),
    ('CheekSuckRight', 20, itemgetter(LipShapeV2.CheekSuck)),
    ('TongueUp', 73, itemgetter(LipShapeV2.TongueUp)),
    ('TongueDown', 74, itemgetter(LipShapeV2.TongueDown)),
    ('TongueLeft', 76, itemgetter(LipShapeV2.TongueLeft)),
    ('TongueRight', 75, itemgetter(LipShapeV2.TongueRight)),
    ('TongueRoll', 77, itemgetter(LipShapeV2.TongueRoll)),
    ('CheekSquintLeft', 17, itemgetter(LipShapeV2.MouthSmileLeft)),
    ('CheekSquintRight', 16, itemgetter(LipShapeV2.MouthSmileRight)),
    ('MouthDimpleLeft', 65, itemgetter(LipShapeV2.MouthSmileLeft)),
    ('MouthDimpleRight', 64, itemgetter(LipShapeV2.MouthSmileRight)),
    ('MouthStretchLeft', 63, itemgetter(LipShapeV2.MouthSadLeft)),
    ('MouthStretchRight', 62, itemgetter(LipShapeV2.MouthSadRight)),
)


class ModuleLipTrial(ModuleTrial):
    channel = 'lip'
    channel_mask = 2
    match_key = 'matching_facial_updates'
    span_key = 'matched_jaw_open_span'

    shapes = tuple((name, index) for name, index, _ in _LIP_OUTPUTS)

    def observe(self, frame):
        self.latest_samples[self.sdk_values(frame.data)] = frame.published_monotonic_ns

    @staticmethod
    def sdk_values(data):
        weights = data.weights
        return tuple(project(weights) for _, _, project in _LIP_OUTPUTS)

    @classmethod
    def read_update(cls, body):
        values = tuple(struct.unpack_from('<f',body,68 + 4*index)[0] for _, index in cls.shapes)
        return values, (values[0],)

    def report(self):
        return {**super().report(), 'compared_shapes': [name for name, _ in self.shapes]}


class CombinedModuleTrial(ModuleTrial):
    """Require both producers to match the very same unified IPC update."""
    channel = 'eye and lip'
    channel_mask = 3
    _gaze_state = {(True, True): 'both', (True, False): 'left_only',
                   (False, True): 'right_only', (False, False): 'neither'}
    _match_state = {(True, True): 'both', (True, False): 'eye_only',
                    (False, True): 'lip_only', (False, False): 'neither'}

    def __init__(self, module, application):
        super().__init__(module, application)
        self.lip_samples = {}
        self.first_match_ns = self.last_match_ns = None
        self.first_update_ns = self.last_update_ns = None
        self.longest_match_gap_ns = None
        self.gaze_availability = dict.fromkeys(self._gaze_state.values(), 0)
        self.recent_sdk_matches = dict.fromkeys(self._match_state.values(), 0)
        self.valid_jaw_updates = 0
        self.usable_binocular_and_jaw_updates = 0

    def observe(self, frame):
        if frame.kind == 'eye':
            self.latest_samples[ModuleEyeTrial.sdk_values(frame.data)] = frame.published_monotonic_ns
        elif frame.kind == 'lip':
            self.lip_samples[ModuleLipTrial.sdk_values(frame.data)] = frame.published_monotonic_ns
        else:
            raise ValueError('Expected a live eye or lip v2 sample')

    def expire_samples(self, cutoff):
        super().expire_samples(cutoff)
        self.lip_samples = {key: stamp for key,stamp in self.lip_samples.items() if stamp >= cutoff}

    def match_update(self, body):
        eyes, gaze = ModuleEyeTrial.read_update(body)
        lips, jaw = ModuleLipTrial.read_update(body)
        movement = (*gaze, *jaw)
        now = time.monotonic_ns()
        if self.first_update_ns is None:
            self.first_update_ns = now
        self.last_update_ns = now
        left = all(math.isfinite(v) and v != _INVALID for v in gaze[:2])
        right = all(math.isfinite(v) and v != _INVALID for v in gaze[2:])
        jaw_valid = math.isfinite(jaw[0]) and jaw[0] != _INVALID
        self.gaze_availability[self._gaze_state[left, right]] += 1
        self.valid_jaw_updates += jaw_valid
        self.usable_binocular_and_jaw_updates += int(left and right and jaw_valid)
        eye_matches, lip_matches = eyes in self.latest_samples, lips in self.lip_samples
        self.recent_sdk_matches[self._match_state[eye_matches, lip_matches]] += 1
        if not (eye_matches and lip_matches and left and right and jaw_valid):
            return
        self.matches += 1
        self.movement_min = list(map(min,self.movement_min,movement)) if self.movement_min else list(movement)
        self.movement_max = list(map(max,self.movement_max,movement)) if self.movement_max else list(movement)
        if self.first_match_ns is None:
            self.first_match_ns = now
        else:
            self.longest_match_gap_ns = max(self.longest_match_gap_ns or 0, now - self.last_match_ns)
        self.last_match_ns = now

    def report(self):
        spans = [high-low for low,high in zip(self.movement_min or [0.]*5, self.movement_max or [0.]*5)]
        duration = (self.last_match_ns-self.first_match_ns)/1e9 if self.first_match_ns is not None else 0.
        left, right, jaw = max(spans[:2]), max(spans[2:4]), spans[4]
        timing = {
            'first_to_last_update_seconds': ((self.last_update_ns-self.first_update_ns)/1e9
                                             if self.first_update_ns is not None else None),
            'seconds_before_first_match': ((self.first_match_ns-self.first_update_ns)/1e9
                                          if self.matches else None),
            'longest_seconds_between_matches': (self.longest_match_gap_ns/1e9
                                                if self.longest_match_gap_ns is not None else None),
            'seconds_after_last_match': ((self.last_update_ns-self.last_match_ns)/1e9
                                         if self.matches else None),
        }
        return dict(initialized=self.initialized, unified_updates=self.updates, matching_joint_updates=self.matches,
                    compared_facial_shapes=[name for name, _ in ModuleLipTrial.shapes],
                    gaze_availability_updates=self.gaze_availability.copy(), valid_jaw_updates=self.valid_jaw_updates,
                    usable_binocular_and_jaw_updates=self.usable_binocular_and_jaw_updates,
                    recent_sdk_value_matches=self.recent_sdk_matches.copy(), joint_observation_timing=timing,
                    first_to_last_joint_match_seconds=duration, left_gaze_component_span=left,
                    right_gaze_component_span=right, unified_jaw_open_span=jaw, teardown_acknowledged=self.teardown,
                    error=self.error, passed=self.initialized and self.teardown and self.error is None and
                    self.matches >= 2 and duration >= 1. and min(left,right,jaw) > .01)
