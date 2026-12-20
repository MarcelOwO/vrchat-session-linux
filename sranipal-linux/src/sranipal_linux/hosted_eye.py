"""Pure, independently owned numerical branches for hosted eye modules.

Acquisition and model inference belong to the caller. This class never calls
the runtime host or a device. Its serial scheduling policy consumes one input
per running predictor per feed, and one retained input on a real Start. The
two-entry queues reproduce bounded retained input, not Windows thread timing.
Unrelated continuous feeds do not wake an unlinked or stopped-camera branch.
"""
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from functools import cached_property
import math
import struct
import threading
import time

import numpy as np

from .eye_measurements import HtcCallbackSample, WearableVerboseSample
from .eye_postprocess import EyePostprocessor
from .eye_numerics import create_eye_postprocessor, eye_numeric_backend
from .frames import EyeDataV2, Verbose, validate_frame
from .gaze_filter import GazeSensitivity, GazeSmoother
from .gaze_numerics import create_gaze_smoother, gaze_numeric_backend
from .lip_tracker import _int32, _raw_values
from .runtime_protocol import ModuleCommand
from .hosted_publications import HostedPublications, NativeModulePublications, module_publications


@dataclass(frozen=True)
class HostedEyeSnapshot:
    kind: int
    fields: tuple[bytes, ...]
    identity: int
    published_monotonic_ns: int
    camera_input: 'HostedEyeSnapshot | None' = None

    @cached_property
    def sdk_v2_body(self):
        from .eye_snapshot import hosted_body
        return hosted_body(self)


@dataclass(frozen=True)
class _Input:
    camera: HostedEyeSnapshot
    raw: tuple[float, ...]


@dataclass
class _Module:
    kind: int
    handle: int
    callbacks: HostedPublications | NativeModulePublications
    state: int = 0
    snapshot: HostedEyeSnapshot | None = None
    processor: EyePostprocessor | None = None
    smoother: GazeSmoother | None = None
    bypass: bool = False
    values: tuple[float, ...] = ()
    pending: deque = field(default_factory=lambda: deque(maxlen=2))


class HostedEyeModules:
    """Mirror successful host lifecycle transitions under an independent lock.

    Lock order is host lock, then this lock. No operation here acquires the
    host lock. Returned snapshots contain only immutable values. Cached output
    is retained on Stop; the caller applies API state and availability gates.
    """

    def __init__(self, *, clock_ns=time.monotonic_ns, numeric_backend=None, callback_backend='python'):
        if not callable(clock_ns):
            raise TypeError('Expected a monotonic publication clock')
        self.numeric_backend = eye_numeric_backend() if numeric_backend is None else numeric_backend
        if self.numeric_backend not in ('python', 'rust'):
            raise ValueError('Unknown hosted eye numerical backend')
        self.gaze_numeric_backend = gaze_numeric_backend()
        self._callback_backend = callback_backend
        self._clock_ns = clock_ns
        self._lock = threading.RLock()
        self._modules = {}
        self._handles = {}
        self._links = set()
        self._sensitivity = GazeSensitivity()
        self._identity = 0
        self._v2_generation = 0
        self._status = deque()
        self.missing_raw_inputs = 0
        self.processing_errors = {12: 0, 14: 0}
        self.last_processing_error = {12: None, 14: None}

    def _module(self, kind, handle=None):
        module = self._modules.get(kind)
        if module is None or (handle is not None and module.handle != handle):
            raise ValueError('Unknown hosted eye module identity')
        return module

    def create(self, kind, handle):
        if kind not in (11, 12, 14) or type(handle) is not int or handle < 0:
            raise ValueError('Expected an eye module kind and nonnegative handle')
        with self._lock:
            if kind in self._modules:
                self._module(kind, handle)
                return
            if handle in self._handles:
                raise ValueError('Hosted eye handle already belongs to another kind')
            module = _Module(kind, handle, module_publications(kind, self._callback_backend))
            if kind == 11:
                module.smoother = create_gaze_smoother(self._sensitivity, backend=self.gaze_numeric_backend)
            else:
                module.values = (0.,) * (6 if kind == 12 else 30)
            self._modules[kind] = module
            self._handles[handle] = kind
            if kind == 14:
                self._v2_generation += 1

    def _discard_status(self, kind):
        column = 0 if kind == 12 else 1
        self._status = deque(row for row in self._status if row[column] is None)

    def command(self, command, kind, handle, before_state, after_state):
        """Apply an already successful registry command; no ownership policy."""
        with self._lock:
            module = self._module(kind, handle)
            if module.state != before_state:
                raise ValueError('Hosted eye state differs from the registry transition')
            if command == ModuleCommand.DESTROY:
                module.callbacks.close()
                del self._modules[kind]
                del self._handles[handle]
                self._links.difference_update(edge for edge in tuple(self._links) if handle in edge)
                if kind in (12, 14):
                    self._discard_status(kind)
                if kind == 14:
                    self._v2_generation += 1
                return
            if after_state not in (0, 1, 2, 3, 4):
                raise ValueError('Invalid hosted eye lifecycle state')
            if before_state != after_state and after_state != 2:
                module.callbacks.invalidate()
            if command == ModuleCommand.INITIALIZE and before_state in (0, 4) and after_state == 1:
                module.snapshot = None
                if kind in (12, 14):
                    module.processor = create_eye_postprocessor(1 if kind == 12 else 2,
                                                                 backend=self.numeric_backend)
                    module.values = (0.,) * (6 if kind == 12 else 30)
                    self._discard_status(kind)
            elif command == ModuleCommand.RELEASE and before_state == 3 and after_state == 4:
                module.snapshot = None
            module.state = after_state
            if command == ModuleCommand.START and before_state in (1, 3) and after_state == 2 and kind in (12, 14):
                self._consume(module, self._clock_ns())

    def link(self, source_handle, destination_handle, enabled):
        if type(enabled) is not bool:
            raise ValueError('Expected a Boolean link selection')
        with self._lock:
            if self._handles.get(source_handle) != 11 or self._handles.get(destination_handle) not in (12, 14):
                raise ValueError('Expected an eye camera-to-predictor link')
            edge = source_handle, destination_handle
            if enabled:
                self._links.add(edge)
            else:
                self._links.discard(edge)

    def reset(self):
        with self._lock:
            for module in self._modules.values():
                module.callbacks.close()
            self._modules.clear()
            self._handles.clear()
            self._links.clear()
            self._status.clear()
            self._v2_generation += 1

    def read(self, kind):
        with self._lock:
            module = self._modules.get(kind)
            return None if module is None else module.snapshot

    def callback_publications(self, kind):
        with self._lock:
            return self._module(kind).callbacks

    def start_capture_generation(self):
        """Retain module filters while retiring all frames from the previous source."""
        with self._lock:
            for module in self._modules.values():
                module.pending.clear()
                module.snapshot = None
                module.callbacks.invalidate()
            self._status.clear()

    def read_bundle(self):
        with self._lock:
            return {kind: module.snapshot for kind, module in self._modules.items() if module.snapshot is not None}

    def get_sensitivity(self):
        with self._lock:
            return self._sensitivity.value

    def set_sensitivity(self, value):
        with self._lock:
            self._module(11).smoother.set_sensitivity(value)

    def set_bypass(self, kind, enabled):
        if kind not in (12, 14) or type(enabled) is not bool:
            raise ValueError('Expected an eye predictor and Boolean bypass selection')
        with self._lock:
            self._module(kind).bypass = enabled

    def needs_raw(self):
        with self._lock:
            camera = self._modules.get(11)
            for kind in (12, 14):
                module = self._modules.get(kind)
                if module is not None and (
                    (module.state == 2 and not module.bypass) or
                    (camera is not None and module.state in (1, 2, 3, 4)
                     and (camera.handle, module.handle) in self._links)
                ):
                    return True
            return False

    def drain_status(self):
        """Return new non-bypass processing events; the producer owns HID I/O."""
        with self._lock:
            rows = tuple(self._status)
            self._status.clear()
            return rows

    @staticmethod
    def _publication_time(published_ns):
        if type(published_ns) is not int or published_ns < 0:
            raise ValueError('Expected nonnegative monotonic publication nanoseconds')
        return published_ns

    def _snapshot(self, kind, fields, published_ns, camera_input=None):
        self._publication_time(published_ns)
        self._identity += 1
        return HostedEyeSnapshot(kind, tuple(bytes(value) for value in fields), self._identity,
                                 published_ns, camera_input)

    def feed(self, measurement, image_bytes, raw, *, sequence, timestamp_ms, gaze_time, published_ns):
        """Deliver one original, unfiltered sample and an optional packed image.

        Missing raw inference can occur if a link is established after the
        producer checked needs_raw. Publish the camera, but do not enqueue an
        input whose numerical result is unavailable. The next feed can supply
        inference; continuous acquisition must not fail because of that race.
        """
        with self._lock:
            published_ns = self._publication_time(published_ns)
            delivered = set()
            camera = self._modules.get(11)
            if camera is not None and camera.state == 2:
                if not isinstance(measurement, (HtcCallbackSample, WearableVerboseSample)):
                    raise TypeError('Expected an original eye measurement')
                _int32(sequence, 'sequence')
                _int32(timestamp_ms, 'timestamp_ms')
                if image_bytes is None:
                    image = b''
                    if raw is not None:
                        raise ValueError('Raw eye inference requires a camera image')
                else:
                    if not isinstance(image_bytes, (bytes, bytearray, memoryview)):
                        raise TypeError('Expected packed eye image bytes')
                    image = bytes(image_bytes)
                    if len(image) != 20000:
                        raise ValueError('Expected a 20000-byte packed eye image')
                raw_values = None if raw is None else tuple(float(value) for value in _raw_values(raw, 5))
                frame = EyeDataV2()
                frame.frame_sequence, frame.timestamp = sequence, timestamp_ms
                frame.verbose = measurement.verbose
                validate_frame(frame)
                filters = deepcopy(camera.smoother.filters)
                try:
                    frame.verbose = camera.smoother.apply(frame.verbose, gaze_time)
                    validate_frame(frame)
                    snapshot = self._snapshot(11, (image, struct.pack('<i', sequence),
                                                   struct.pack('<i', timestamp_ms), bytes(frame.verbose)), published_ns)
                except BaseException:
                    camera.smoother.filters = filters
                    raise
                camera.snapshot = snapshot
                camera.callbacks.publish(snapshot)
                if image:
                    for kind in (12, 14):
                        module = self._modules.get(kind)
                        if module is not None and (camera.handle, module.handle) in self._links:
                            if raw_values is None:
                                self.missing_raw_inputs += 1
                            else:
                                module.pending.append(_Input(snapshot, raw_values))
                                delivered.add(kind)
            for kind in (12, 14):
                module = self._modules.get(kind)
                if module is not None and module.state == 2 and kind in delivered:
                    self._consume(module, published_ns)

    def _consume(self, module, published_ns):
        if not module.pending or module.processor is None:
            return
        self._publication_time(published_ns)
        queued = module.pending[0]
        verbose = Verbose.from_buffer_copy(queued.camera.fields[3])
        memory = module.processor.memory
        before = bytes(memory)
        try:
            if module.bypass:
                values = (0., verbose.left.openness, verbose.right.openness, *module.values[3:])
            else:
                arguments = bool(verbose.left.validity & 1), bool(verbose.right.validity & 1)
                output = module.processor.step(queued.raw, left_origin_valid=arguments[0],
                                               right_origin_valid=arguments[1])
                values = tuple(float(value) for value in output)
            expected = 6 if module.kind == 12 else 30
            if len(values) != expected or not all(math.isfinite(value) for value in values):
                raise ValueError('Invalid hosted eye prediction output')
            fields = (struct.pack(f'<{expected}f', *values), queued.camera.fields[0],
                      queued.camera.fields[1], queued.camera.fields[2])
            snapshot = self._snapshot(module.kind, fields, published_ns, queued.camera)
        except BaseException as error:
            memory[:] = before
            if not isinstance(error, Exception):
                raise
            self.processing_errors[module.kind] += 1
            self.last_processing_error[module.kind] = str(error)
            return
        module.pending.popleft()
        module.values = values
        module.snapshot = snapshot
        module.callbacks.publish(snapshot)
        if not module.bypass:
            self._status.append((values if module.kind == 12 else None,
                                 values if module.kind == 14 else None, self._v2_generation))
