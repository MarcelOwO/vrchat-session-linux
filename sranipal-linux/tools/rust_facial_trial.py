"""Private SDK reader and diagnostics for the standalone Rust facial trial."""
import ctypes as C
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
from contextlib import ExitStack

from sranipal_linux.frames import LipDataV1, LipDataV2
from sranipal_linux.lip_shapes import LipShapeV2

PROJECT = Path(__file__).resolve().parents[1]
EXECUTABLE = PROJECT / 'rust/target/release/sranipal-facial'
SDK = PROJECT / 'build/native/libSRanipal.so'


def observe_sdk():
    """Run in a fresh process with its SDK pinned to the private trial directory."""
    sdk = C.CDLL(str(SDK))
    sdk.Initial.argtypes = [C.c_int, C.c_void_p]
    sdk.Release.argtypes = [C.c_int]
    sdk.GetLipData.argtypes = [C.POINTER(LipDataV1)]
    sdk.GetLipData_v2.argtypes = [C.POINTER(LipDataV2)]
    initialized = set()
    count = 0
    minimum = maximum = previous = None
    directory = Path(os.environ['SRANIPAL_LINUX_FRAME_DIR'])
    print('ready', flush=True)
    try:
        while not select.select([sys.stdin], [], [], .005)[0]:
            for kind, name in [(1, 'lip-v1.frame'), (3, 'lip.frame')]:
                if kind not in initialized and (directory/name).is_file() and sdk.Initial(kind, None) == 0:
                    initialized.add(kind)
            if len(initialized) < 2:
                continue
            legacy, modern = LipDataV1(), LipDataV2()
            if sdk.GetLipData(C.byref(legacy)) or sdk.GetLipData_v2(C.byref(modern)):
                continue
            key = (modern.frame, modern.time)
            if key == previous or key != (legacy.frame, legacy.time):
                continue
            previous = key
            # Slot 26 of v1 can vary with presence alone. Require expression motion.
            values = [*legacy.weights[:26], modern.weights[LipShapeV2.JawOpen]]
            minimum = list(map(min, minimum, values)) if minimum is not None else values
            maximum = list(map(max, maximum, values)) if maximum is not None else values
            count += 1
    finally:
        for kind in initialized:
            sdk.Release(kind)
    span = [b-a for a,b in zip(minimum or (), maximum or ())]
    return {'matched_sequences': count, 'legacy_expression_span': max(span[:-1], default=0.),
            'jaw_open_span': span[-1] if span else 0.}


class RustFacialTrial:
    def __init__(self, stack: ExitStack, directory):
        self.log = stack.enter_context(tempfile.TemporaryFile('w+b'))
        env = {key:value for key,value in os.environ.items() if not key.startswith('SRANIPAL_')}
        env['SRANIPAL_LINUX_FRAME_DIR'] = directory
        self.reader = stack.enter_context(subprocess.Popen(
            [sys.executable, __file__], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            start_new_session=True, text=True))
        stack.callback(self.stop_reader)
        if not select.select([self.reader.stdout], [], [], 5)[0] or self.reader.stdout.readline().strip() != 'ready':
            raise RuntimeError('Could not initialize the isolated native lip SDK reader')

    def stop_reader(self):
        if not self.reader.stdin.closed:
            self.reader.stdin.close()
        try:
            self.reader.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.reader.kill()
            self.reader.wait()

    def report(self):
        self.stop_reader()
        if self.reader.returncode:
            raise RuntimeError(f'Native SDK reader exited with status {self.reader.returncode}')
        sdk = json.loads(self.reader.stdout.read())
        self.log.seek(0)
        # The Rust producer writes a single small JSON report on stream shutdown.
        packet = self.log.read(65537)
        if len(packet) > 65536:
            raise ValueError('Oversized Rust facial runtime report')
        summary = json.loads(packet) if packet else {}
        return sdk, summary


def diagnostics(summary):
    metrics = summary.get('metrics', {})
    names = {'dual_presence_samples':'presence_samples', 'dual_presence_above_threshold':'presence_above_threshold',
             'dual_expression_gate_frames':'expression_gate_frames'}
    result = {key:metrics.get(source) for key,source in names.items()}
    for key in ('pixel_changes', 'frame_wait_timeouts', 'consecutive_wait_timeouts',
                'capture_to_output_samples', 'captures_over_frame_interval'):
        result[key] = metrics.get(key)
    for key in ('effective_packing', 'stream_start_exchange', 'mean_tracker_processing_ms', 'mean_capture_to_output_ms'):
        result[key] = summary.get(key)
    for key in ('damaged_frames', 'short_frames', 'missing_driver_frames', 'superseded_frames',
                'driver_frame_age_ms','driver_sequence_discontinuities'):
        result[key] = summary.get('source', {}).get(key)
    return result


if __name__ == '__main__':
    print(json.dumps(observe_sdk()), flush=True)
