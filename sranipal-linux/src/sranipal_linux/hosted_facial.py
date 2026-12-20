"""Independent numerical state and snapshots for hosted facial modules.

The caller owns capture and model inference. A running camera delivers one
input to each linked predictor; a running predictor consumes one queued input
on delivery or on a genuine Start. The retained two-entry queues describe a
bounded serial scheduling policy, not Windows worker timing or wake coalescing.

Camera counters and lip numerical histories belong to their module objects.
Unlike eye predictors, lip Initial does not allocate fresh numerical history.
See facial-camera-lifecycle.json, lip-initial-lifetime.json and
runtime-worker-scheduling.json in the project's evidence directory.
"""
from collections import deque
from dataclasses import dataclass, field
import math
import struct
import threading
import time

from .lip_postprocess import LipPostprocessor
from .lip_postprocess_v1 import LipPostprocessorV1
from .lip_numerics import create_lip_postprocessor, lip_numeric_backend
from .lip_tracker import _int32, _processing_transaction, _raw_values
from .runtime_protocol import ModuleCommand
from .hosted_publications import HostedPublications, NativeModulePublications, module_publications


@dataclass(frozen=True)
class HostedFacialSnapshot:
    kind: int
    fields: tuple[bytes, ...]
    identity: int
    published_monotonic_ns: int


@dataclass(frozen=True)
class _Input:
    camera: HostedFacialSnapshot
    raw: tuple[float, ...]


@dataclass
class _Module:
    kind: int
    handle: int
    callbacks: HostedPublications | NativeModulePublications
    state: int = 0
    sequence: int = 0
    snapshot: HostedFacialSnapshot | None = None
    processor: LipPostprocessor | None = None
    pending: deque = field(default_factory=lambda: deque(maxlen=2))


class HostedFacialModules:
    """Apply successful registry transitions without owning API owner policy.

    The host may acquire its lock before this object's lock. No method here
    acquires a host lock or performs I/O. Snapshots are immutable; API state
    and source-availability gates remain the caller's responsibility.
    """

    def __init__(self, *, clock_ns=time.monotonic_ns, callback_backend='python'):
        if not callable(clock_ns):
            raise TypeError('Expected a monotonic publication clock')
        self._callback_backend = callback_backend
        self._clock_ns = clock_ns
        self.numeric_backend = lip_numeric_backend()
        self._lock = threading.RLock()
        self._modules = {}
        self._handles = {}
        self._links = set()
        self._identity = 0
        self.processing_errors = {10: 0, 15: 0}
        self.last_processing_error = {10: None, 15: None}

    def _module(self, kind, handle=None):
        module = self._modules.get(kind)
        if module is None or (handle is not None and module.handle != handle):
            raise ValueError('Unknown hosted facial module identity')
        return module

    def create(self, kind, handle):
        if kind not in (9, 10, 15) or type(handle) is not int or handle < 0:
            raise ValueError('Expected a facial module kind and nonnegative handle')
        with self._lock:
            if kind in self._modules:
                self._module(kind, handle)
                return
            if handle in self._handles:
                raise ValueError('Hosted facial handle already belongs to another kind')
            module = _Module(kind, handle, module_publications(kind, self._callback_backend))
            if kind == 10:
                module.processor = create_lip_postprocessor(1,backend=self.numeric_backend)
            elif kind == 15:
                module.processor = create_lip_postprocessor(2,backend=self.numeric_backend)
            self._modules[kind] = module
            self._handles[handle] = kind

    def command(self, command, kind, handle, before_state, after_state):
        """Mirror an already successful command, including idempotent calls."""
        with self._lock:
            module = self._module(kind, handle)
            if module.state != before_state:
                raise ValueError('Hosted facial state differs from the registry transition')
            if command == ModuleCommand.DESTROY:
                module.callbacks.close()
                del self._modules[kind]
                del self._handles[handle]
                self._links.difference_update(edge for edge in tuple(self._links) if handle in edge)
                return
            if after_state not in (0, 1, 2, 3, 4):
                raise ValueError('Invalid hosted facial lifecycle state')
            if before_state != after_state and after_state != 2:
                module.callbacks.invalidate()
            if command == ModuleCommand.INITIALIZE and before_state in (0, 4) and after_state == 1:
                module.snapshot = None
            elif command == ModuleCommand.RELEASE and before_state == 3 and after_state == 4:
                module.snapshot = None
            module.state = after_state
            if command == ModuleCommand.START and before_state in (1, 3) and after_state == 2 and kind in (10, 15):
                self._consume(module, self._clock_ns())

    def link(self, source_handle, destination_handle, enabled):
        if type(enabled) is not bool:
            raise ValueError('Expected a Boolean link selection')
        with self._lock:
            if self._handles.get(source_handle) != 9 or self._handles.get(destination_handle) not in (10, 15):
                raise ValueError('Expected a facial camera-to-predictor link')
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

    def read(self, kind):
        with self._lock:
            module = self._modules.get(kind)
            return None if module is None else module.snapshot

    def callback_publications(self, kind):
        with self._lock:
            return self._module(kind).callbacks

    def invalidate_callbacks(self):
        with self._lock:
            for module in self._modules.values():
                module.callbacks.invalidate()

    def start_capture_generation(self):
        """Keep linked modules and their filters, void input/output from the previous capture."""
        with self._lock:
            for module in self._modules.values():
                module.pending.clear()
                module.snapshot = None
                module.callbacks.invalidate()

    def read_bundle(self):
        with self._lock:
            return {kind: module.snapshot for kind, module in self._modules.items() if module.snapshot is not None}

    @staticmethod
    def _publication_time(published_ns):
        if type(published_ns) is not int or published_ns < 0:
            raise ValueError('Expected nonnegative monotonic publication nanoseconds')
        return published_ns

    def _snapshot(self, kind, fields, published_ns):
        self._publication_time(published_ns)
        fields = tuple(bytes(value) for value in fields)
        self._identity += 1
        return HostedFacialSnapshot(kind, fields, self._identity, published_ns)

    def feed(self, image_bytes, raw, *, timestamp_ms, published_ns):
        """Deliver a packed image and its matching model result exactly once.

        A stopped or absent camera ignores the feed. With a running camera,
        validate and copy the entire input before committing its counter or
        output. An individual predictor failure retains that predictor's
        input, history and snapshot without blocking the other branch.
        """
        with self._lock:
            published_ns = self._publication_time(published_ns)
            camera = self._modules.get(9)
            if camera is None or camera.state != 2:
                return
            _int32(timestamp_ms, 'timestamp_ms')
            if not isinstance(image_bytes, (bytes, bytearray, memoryview)):
                raise TypeError('Expected packed facial image bytes')
            image = bytes(image_bytes)
            if len(image) != 320000:
                raise ValueError('Expected a 320000-byte packed facial image')
            raw_values = tuple(float(value) for value in _raw_values(raw, 30))
            sequence = (camera.sequence + 1) & 0xffffffff
            snapshot = self._snapshot(9, (image, struct.pack('<I', sequence),
                                          struct.pack('<i', timestamp_ms)), published_ns)
            camera.sequence = sequence
            camera.snapshot = snapshot
            camera.callbacks.publish(snapshot)
            for kind in (10, 15):
                module = self._modules.get(kind)
                if module is not None and (camera.handle, module.handle) in self._links:
                    module.pending.append(_Input(snapshot, raw_values))
                    if module.state == 2:
                        self._consume(module, published_ns)

    def _consume(self, module, published_ns):
        if not module.pending:
            return
        self._publication_time(published_ns)
        queued = module.pending[0]
        try:
            with _processing_transaction(module.processor):
                values = tuple(float(value) for value in module.processor.step(queued.raw))
                expected = 27 if module.kind == 10 else 60
                if len(values) != expected or not all(math.isfinite(value) for value in values):
                    raise ValueError('Invalid hosted facial prediction output')
                fields = (struct.pack(f'<{expected}f', *values), *queued.camera.fields)
                snapshot = self._snapshot(module.kind, fields, published_ns)
        except Exception as error:
            self.processing_errors[module.kind] += 1
            self.last_processing_error[module.kind] = str(error)
            return
        module.pending.popleft()
        module.snapshot = snapshot
        module.callbacks.publish(snapshot)
