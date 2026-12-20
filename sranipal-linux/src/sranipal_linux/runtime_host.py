"""Loopback context and liveness endpoints owned by a running tracking service."""
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import select
import os
import struct
import tempfile
import socket
import socketserver
import threading
import time

# sr_runtime.exe checks the profile, then sleeps for 2,000 ms.
_DESKTOP_EYE_POLL_SECONDS = 2.0

from .runtime_protocol import ModuleCommand
from .runtime_module_registry import create_runtime_registry
from .runtime_server import ContextRequests, serve_alive_connection, serve_context_connection


# Fixed output lengths for the SDK fields served by this host, indexed by module and field.
_OUTPUT_SIZES = {
    9: {0: 320000, 1: 4, 2: 4},
    10: {0: 27*4, 1: 320000, 2: 4, 3: 4},
    11: {0: 20000, 1: 4, 2: 4, 3: 200},
    12: {0: 6*4, 1: 20000, 2: 4, 3: 4},
    14: {0: 30*4, 1: 20000, 2: 4, 3: 4},
    15: {0: 60*4, 1: 320000, 2: 4, 3: 4},
}


class _Endpoint(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

    def __init__(self, port, handler):
        self._peers = set()
        self._lock = threading.Lock()
        super().__init__(("127.0.0.1", port), handler)

    def process_request(self, request, address):
        with self._lock:
            if len(self._peers) >= 32:
                self.close_request(request)
                return
            self._peers.add(request)
        try:
            super().process_request(request, address)
        except BaseException:
            self.shutdown_request(request)
            raise

    def shutdown_request(self, request):
        with self._lock:
            self._peers.discard(request)
        super().shutdown_request(request)

    def run(self):
        self.serve_forever(.05)

    def stop(self):
        self.shutdown()
        with self._lock:
            for peer in self._peers:
                try:
                    peer.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def _eye_output_parts(kind, frame):
    from .frames import EYE_IMAGE_END, EYE_LEGACY_VALUES_END, EYE_VERBOSE_END
    aux = frame.auxiliary or b''
    sequence = struct.pack('<i', frame.data.frame_sequence)
    timestamp = struct.pack('<i', frame.data.timestamp)
    image = aux[EYE_LEGACY_VALUES_END:EYE_IMAGE_END]
    if kind == 11:
        return image, sequence, timestamp, aux[:EYE_VERBOSE_END]
    values = aux[EYE_VERBOSE_END:EYE_LEGACY_VALUES_END] if kind == 12 else aux[EYE_IMAGE_END:]
    return values, image, sequence, timestamp


def _read_output_frame(kind, needs_aux, camera_versions, seen=None):
    from .live_readout import read_live_frame
    if kind == 9:
        versions = camera_versions
    elif kind == 10:
        versions = ('lip-v1',)
    elif kind == 15:
        versions = ('lip',)
    else:
        versions = ('eye',)
    newest = None
    for version in versions:
        try:
            frame = read_live_frame(version, include_auxiliary=needs_aux,
                                    skip_identity=seen.get(version) if seen is not None else None)
        except (RuntimeError, OSError, ValueError):
            if kind == 9:
                continue
            raise
        if frame is None:
            continue
        if seen is not None:
            seen[version] = frame.identity
        if needs_aux and frame.auxiliary is None:
            continue
        if newest is None or frame.published_monotonic_ns > newest.published_monotonic_ns:
            newest = frame
    return newest


def _lip_output_parts(kind, frame):
    metadata = struct.pack('<i',frame.data.frame), struct.pack('<i',frame.data.time)
    if kind == 9:
        return frame.auxiliary, *metadata
    return bytes(frame.data.weights), frame.auxiliary, *metadata


def _serve_subscriber(peer, kind, running, camera_versions, *, generation=None, publications=None, lifetime=None):
    from .frames import EYE_PREDICTION_END
    peer.settimeout(1)
    with peer.makefile('rb') as reader, ExitStack() as resources:
        if reader.read(8) != bytes.fromhex('0053500000210000'):
            return
        # Install the reader before acknowledging the SUB handshake. Events
        # can start arriving as soon as the peer receives the acknowledgement.
        next_event = resources.enter_context(publications.subscribe()) if publications is not None else None
        peer.sendall(bytes.fromhex('0053500000200000'))
        previous = None
        seen = {}
        seen_generation = None
        poller = select.poll()
        poller.register(peer, select.POLLIN)
        while not poller.poll(0 if next_event is not None else 8):
            if lifetime is not None and not lifetime():
                return
            if next_event is not None:
                # A publication wakes the reader immediately. The timeout only
                # bounds how long an idle peer takes to notice disconnects.
                event = next_event(.05)
                if event is None:
                    continue
                epoch, snapshot = event
                parts = snapshot.fields
                if kind == 11 and not parts[0]:
                    # The camera callback ABI always reserves its image slot.
                    # Wearable-only callbacks carry zero padding here; explicit
                    # image getters still report unavailable image data.
                    parts = (bytes(20000), *parts[1:])
                if any(len(part) != _OUTPUT_SIZES[kind][field]
                       for field, part in enumerate(parts)):
                    continue
                if not running(kind) or not publications.is_current(epoch):
                    continue
                if lifetime is not None and not lifetime():
                    return
                payload = b''.join(parts)
                peer.sendall(struct.pack('>Q', len(payload)) + payload)
                continue
            if not running(kind):
                continue
            epoch = generation(kind) if generation is not None else None
            if epoch != seen_generation:
                # A fresh capture may restart its sequence and repeat the last
                # image. Deduplicate only within one producer lifetime.
                previous, seen = None, {}
                seen_generation = epoch
            before_seen = seen.copy()
            try:
                frame = _read_output_frame(kind, True, camera_versions, seen)
            except (RuntimeError, OSError, ValueError):
                continue
            if not running(kind) or (generation is not None and generation(kind) != epoch):
                # A read may already have observed the first recovered frame.
                # Do not suppress it after rejecting this producer transition.
                seen = before_seen
                continue
            if frame is None:
                continue
            if previous is not None and frame.published_monotonic_ns < previous.published_monotonic_ns:
                continue
            if (kind == 9 and previous is not None and frame.kind != previous.kind
                    and (frame.data.frame, frame.data.time) == (previous.data.frame, previous.data.time)
                    and frame.auxiliary == previous.auxiliary):
                # Both lip predictors publish the same camera capture separately.
                previous = frame
                continue
            if kind == 14 and len(frame.auxiliary) != EYE_PREDICTION_END:
                continue
            parts = _eye_output_parts(kind, frame) if kind in (11,12,14) else _lip_output_parts(kind, frame)
            if kind == 11 and len(parts[0]) == 0 and len(parts[3]) == 200:
                parts = (bytes(20000), *parts[1:])
            if any(len(part) != _OUTPUT_SIZES[kind][field] for field, part in enumerate(parts)):
                continue
            if not running(kind) or (generation is not None and generation(kind) != epoch):
                seen = before_seen
                continue
            if lifetime is not None and not lifetime():
                return
            payload = b''.join(parts)
            peer.sendall(struct.pack('>Q', len(payload)) + payload)
            previous = frame


def validate_runtime_ports(ports):
    if ports is None:
        return
    if (len(ports) != 2 or any(type(port) is not int or not 0 <= port <= 65535 for port in ports)
            or ports[0] == ports[1] != 0):
        raise ValueError("Expected distinct runtime ports or zero for automatic selection")


def _ports_from_ini(path):
    import argparse
    import configparser
    import stat

    try:
        with open(path, 'rb', opener=lambda name,flags: os.open(name,flags | os.O_NONBLOCK)) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Runtime configuration must be a regular file")
            blob = stream.read(1024*1024+1)
        if len(blob) > 1024*1024:
            raise ValueError("Runtime configuration exceeds one MiB")
        if blob.startswith((b'\xff\xfe',b'\xfe\xff')):
            content = blob.decode('utf-16')
        else:
            # Both names and values of interest are ASCII even in ANSI profiles.
            content = blob.removeprefix(b'\xef\xbb\xbf').decode('latin-1')
        config = configparser.ConfigParser(interpolation=None, default_section=None)
        config.read_string(content)
        sections = [name for name in config.sections() if name.casefold() == 'runtimeconfig']
        if len(sections) != 1:
            raise ValueError("Expected one [RuntimeConfig] section")
        ports = []
        for key in ('PortMaster','PortAlive'):
            text = config[sections[0]].get(key,'').strip()
            if not text.isascii() or not text.isdecimal():
                raise ValueError(f"Expected a decimal {key} in [RuntimeConfig]")
            ports.append(int(text))
        validate_runtime_ports(ports)
        return tuple(ports)
    except (OSError, ValueError, configparser.Error) as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def add_runtime_port_options(parser):
    ports = parser.add_mutually_exclusive_group()
    ports.add_argument('--runtime-ports', nargs=2, type=int, metavar=('MASTER', 'ALIVE'),
                       help='Serve ViveSR context and liveness on loopback ports (0 selects a free port)')
    ports.add_argument('--runtime-config', dest='runtime_ports', type=_ports_from_ini, metavar='INI',
                       help='Serve on PortMaster and PortAlive from the SRanipal INI [RuntimeConfig] section')


@contextmanager
def _announce_ports(family, ports):
    from .frames import frame_directory
    directory = frame_directory()
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError("Runtime endpoint directory must be owned by the user and protected from other writers")
    # Publish both ports as one immutable record. The exclusive lock expires
    # on close or process death, before a recycled TCP port can be discovered.
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as record:
        try:
            fcntl.flock(record, fcntl.LOCK_EX)
            record.write(struct.pack("<8sHH", b"SRPORT01", *ports))
            record.flush()
            os.replace(record.name, directory / (family + ".ports"))
        except BaseException:
            os.unlink(record.name)
            raise
        yield


class RuntimeHost:
    def __init__(self, service, *, ready_state="streaming", module_types=(11, 12, 14), external_face=False,
                 external_face_input=False, announce=False, registry_backend=None, callback_backend=None,
                 output_backend=None, control_backend=None, transport_backend=None, desktop_eye_settings=None):
        if type(external_face_input) is not bool or (external_face_input and not external_face):
            raise ValueError('External facial input requires the external facial modules')
        from .tracking_numerics import tracking_numeric_backend
        from .rust_callback_hub import callback_backend as select_callback_backend
        self.tracking_numeric_backend = tracking_numeric_backend()
        self._declared_module_types = frozenset(module_types)
        if external_face:
            self._declared_module_types = self._declared_module_types.union((9,10,15))
        self._desktop_eye_settings = desktop_eye_settings
        self.desktop_eye_enabled_at_start = None
        self.announce = announce
        self.external_face = external_face
        self.external_face_input = external_face_input
        self.ready_state = ready_state
        self.service = service
        self._contexts = set()
        self._module_registry = create_runtime_registry(registry_backend)
        self.callback_backend = select_callback_backend(callback_backend)
        from .rust_sdk_outputs import RustSdkOutputs, sdk_output_backend
        self.output_backend = sdk_output_backend(output_backend)
        self._output_codec = RustSdkOutputs() if self.output_backend == 'rust' else None
        from .rust_sdk_control import RustSdkControl, sdk_control_backend
        self.control_backend = sdk_control_backend(control_backend)
        self._control_codec = RustSdkControl() if self.control_backend == 'rust' else None
        from .rust_master_transport import RustMasterTransport, sdk_transport_backend
        self.transport_backend = sdk_transport_backend(transport_backend)
        self._master_transport = RustMasterTransport() if self.transport_backend == 'rust' else None
        self._v2_generation = 0
        self._eye_generation = 0
        self._eye_file_since = 0
        self._face_generation = 0
        self._prediction_bypass = {12: False, 14: False}
        self._lock = threading.Lock()
        self._resources = ExitStack()
        self.ports = None
        self._hosted_eye = None
        self._hosted_facial = None
        self._facial_input_client = None
        self._accept_facial_inputs = False
        self._facial_source_id = None
        self._facial_input_epoch = None
        self._facial_last_input_ns = None
        self._attach_hosted_eye_locked(getattr(service, 'runtime', None))
        self._attach_hosted_facial_locked(getattr(service, 'runtime', service))

    def _attach_hosted_facial_locked(self, runtime):
        attach = getattr(runtime, 'attach_hosted_facial', None)
        if not callable(attach) and not self.external_face_input:
            if self._hosted_facial is not None:
                raise RuntimeError('Replacement facial producer cannot accept hosted numerical state')
            return
        if self._hosted_facial is None:
            from .hosted_facial import HostedFacialModules
            self._hosted_facial = HostedFacialModules(callback_backend=self.callback_backend)
            registry = self._module_registry
            for kind, handle in registry.modules.items():
                if kind not in (9, 10, 15):
                    continue
                self._hosted_facial.create(kind, handle)
                transitions = ((11, 0, 1), (12, 1, 2), (13, 2, 3), (14, 3, 4))
                for command, before, after in transitions[:registry.states[handle]]:
                    self._hosted_facial.command(command, kind, handle, before, after)
            for source, destination in registry.links:
                if registry.kind_for_handle(source) == 9:
                    self._hosted_facial.link(source, destination, True)
        if callable(attach):
            if self.external_face_input:
                raise ValueError('Select a direct or external facial producer, not both')
            attach(self._hosted_facial)

    def _facial_input_received(self, packet):
        # Serialize lifecycle changes and one numerical delivery, never network
        # waits or model evaluation. The transport invokes us outside its locks.
        with self._lock:
            if not self._accept_facial_inputs:
                return
            if self._facial_source_id is not None and packet.source_id != self._facial_source_id:
                raise ValueError('External facial camera identity changed')
            epoch = packet.producer_id, packet.generation
            if epoch != self._facial_input_epoch:
                self._face_generation += 1
                self._hosted_facial.start_capture_generation()
                self._facial_input_epoch = epoch
            self._hosted_facial.feed(packet.image, packet.raw, timestamp_ms=packet.timestamp_ms,
                                     published_ns=packet.published_ns)
            self._facial_source_id = packet.source_id
            self._facial_last_input_ns = packet.published_ns

    def _facial_input_disconnected(self):
        with self._lock:
            self._facial_last_input_ns = None
            self._facial_input_epoch = None
            self._face_generation += 1
            self._hosted_facial.invalidate_callbacks()

    def facial_input_status(self):
        client = self._facial_input_client
        return None if client is None else client.snapshot()

    def _engine(self, kind):
        return self._hosted_eye if kind in (11, 12, 14) else self._hosted_facial if kind in (9, 10, 15) else None

    def _attach_hosted_eye_locked(self, runtime):
        """Bind numerical ownership to the host, across physical reconnects.

        Call under the host lock (or before publishing a new host). The engine
        never calls back into the host, and performs no model or device I/O.
        File-only/test producers retain the explicitly separate frame adapter.
        """
        attach = getattr(runtime, 'attach_hosted_eye', None)
        if not callable(attach):
            if self._hosted_eye is not None:
                raise RuntimeError('Replacement eye producer cannot accept hosted numerical state')
            return
        if self._hosted_eye is None:
            from .hosted_eye import HostedEyeModules
            self._hosted_eye = HostedEyeModules(numeric_backend=getattr(runtime, 'hosted_eye_numeric_backend', None),
                                                callback_backend=self.callback_backend)
            registry = self._module_registry
            for kind, handle in registry.modules.items():
                if kind not in (11, 12, 14):
                    continue
                self._hosted_eye.create(kind, handle)
                state = registry.states[handle]
                transitions = ((11, 0, 1), (12, 1, 2), (13, 2, 3), (14, 3, 4))
                for command, before, after in transitions[:state]:
                    self._hosted_eye.command(command, kind, handle, before, after)
                if kind in self._prediction_bypass:
                    self._hosted_eye.set_bypass(kind, self._prediction_bypass[kind])
            for source, destination in registry.links:
                if registry.kind_for_handle(source) == 11:
                    self._hosted_eye.link(source, destination, True)
        attach(self._hosted_eye)

    @property
    def registry_backend(self):
        return self._module_registry.backend

    @property
    def service_state(self):
        return self.service.state.value if self.service is not None else 'new'

    @property
    def wearable_only(self):
        return getattr(getattr(self.service, 'runtime', None), 'association', None) == 'wearable-only'

    @property
    def module_types(self):
        # Image authorization can select an explicit wearable fallback while
        # an attached replacement is starting; capabilities follow that choice.
        modules = self._declared_module_types
        if self.wearable_only:
            modules = modules.difference((12,14))
        return modules

    @module_types.setter
    def module_types(self, values):
        self._declared_module_types = frozenset(values)

    def replace_service(self, service, *, preparing=False):
        """Reattach a recovered producer without dropping its client contexts.

        The caller must enforce the same device identity before the replacement
        streams and close the previous service. Preparing attaches the new
        producer before startup so settings apply to its first frame. Old
        calibration handles are retired by the previous service.
        In-flight output reads, including callback reads, are rejected if their
        producer changes before validation. Bytes already accepted by a socket
        can still arrive afterward. An external facial producer is independent
        of this host's eye service replacement.
        """
        with self._lock:
            if self.ports is None or (self.service is not None and self.service_state not in ('closed', 'failed')):
                raise RuntimeError('Replacement requires a listening host and a stopped producer')
            allowed = ('new', 'starting', self.ready_state) if preparing else (self.ready_state,)
            if service.state.value not in allowed:
                raise RuntimeError('Replacement producer is not streaming')
            runtime = getattr(service, 'runtime', None)
            self._attach_hosted_eye_locked(runtime)
            self._attach_hosted_facial_locked(getattr(service, 'runtime', service))
            if self._hosted_eye is None and getattr(runtime, 'publish_eye_image', False):
                for kind, enabled in self._prediction_bypass.items():
                    runtime.set_prediction_bypass(kind, enabled)
            self.service = service
            if self._declared_module_types.intersection((11,12,14)):
                self._eye_generation += 1
                if self._hosted_eye is not None:
                    self._hosted_eye.start_capture_generation()
                else:
                    self._eye_file_since = time.monotonic_ns()
            if not self.external_face and self._declared_module_types.intersection((9,10,15)):
                self._face_generation += 1
                if self._hosted_facial is not None:
                    self._hosted_facial.start_capture_generation()
            # Retain each split read's generation marker until its next call;
            # a continuation must reject the old producer, not mix publications.

    def _fresh_facial_input(self):
        from .live_readout import publication_is_fresh
        return publication_is_fresh(self._facial_last_input_ns, time.monotonic_ns())

    def _module_available(self, kind):
        if self.service is None and kind in (11, 12, 14):
            return False
        if not self.external_face or kind not in (9,10,15):
            return True
        if self.external_face_input:
            if self._fresh_facial_input():
                return True
            # A ready camera can accept its first SDK client before the first
            # raw packet arrives. A previously bound camera must re-establish
            # its source identity on the raw link after a loss.
            client = self._facial_input_client
            if self._facial_source_id is not None or client is None or not client.connected:
                return False
        from .facial_readiness import announced_facial_camera
        from .frames import frame_directory
        from .live_readout import LiveFrameError, read_live_frame
        versions = ('lip','lip-v1') if kind == 9 else ('lip-v1',) if kind == 10 else ('lip',)

        def fresh_file():
            for version in versions:
                try:
                    if read_live_frame(version) is not None:
                        return True
                except (LiveFrameError, OSError):
                    continue
            return False

        if fresh_file():
            return True
        # The producer replaces its first frame before releasing the record.
        # Check for that handoff if the camera announcement has already closed.
        return announced_facial_camera(frame_directory(), kind) or fresh_file()

    def _running_module_state(self, kind):
        if kind not in self.module_types:
            return 0
        if self.external_face and kind in (9, 10, 15):
            return 2 if self._module_available(kind) else 0
        service_state = self.service_state
        if service_state == self.ready_state:
            return 2
        if service_state in ("stopping", "closed"):
            return 3
        if service_state in ("new", "starting"):
            return 1
        return 0

    def tracking_status_modules(self):
        """Take one snapshot of camera-to-predictor links that can process this frame."""
        with self._lock:
            active = set()
            registry = self._module_registry
            if registry.context_active:
                camera = registry.modules.get(11)
                for kind in (12, 14):
                    predictor = registry.modules.get(kind)
                    if (registry.states.get(camera) == 2 and kind in self.module_types
                            and (camera, predictor) in registry.links and registry.states.get(predictor) == 2):
                        active.add(kind)
            return frozenset(active), self._v2_generation

    def _retire_eye_prediction(self, kind):
        # Stop/Release and socket EOF retain the global module and its settings.
        # Only actual destruction resets the predictor's configuration/history.
        if kind in self._module_registry.modules:
            return
        if kind == 14:
            self._v2_generation += 1
        self._prediction_bypass[kind] = False
        runtime = getattr(self.service, 'runtime', None)
        if self._hosted_eye is None and getattr(runtime, 'publish_eye_image', False) and runtime.state.value == 'running':
            runtime.set_prediction_bypass(kind,False)

    def _destroy_module_context_locked(self):
        predictions = self._module_registry.modules.keys() & {12, 14}
        self._module_registry.destroy_context()
        if self._hosted_eye is not None:
            self._hosted_eye.reset()
        if self._hosted_facial is not None:
            self._hosted_facial.reset()
        for kind in predictions:
            self._retire_eye_prediction(kind)

    @property
    def context_count(self):
        with self._lock:
            return len(self._contexts)

    def _module_command_locked(self, command, module_id, process_id):
        registry = self._module_registry
        if not registry.context_active:
            return -2
        if module_id not in registry.states:
            return 1011
        kind = registry.kind_for_handle(module_id)
        if command == ModuleCommand.START and registry.states[module_id] in (1, 3):
            if self._running_module_state(kind) != 2:
                return 1023 if self.external_face and kind in (9, 10, 15) else -2
        before = registry.states[module_id]
        status = registry.command(command, module_id, process_id)
        engine = self._engine(kind)
        if not status and engine is not None:
            engine.command(command, kind, module_id, before, registry.states.get(module_id))
        if not status and command == ModuleCommand.DESTROY and kind in (12,14):
            self._retire_eye_prediction(kind)
        return status

    def _apply_desktop_eye_setting(self):
        try:
            enabled = self._desktop_eye_settings.read().enabled
        except (OSError, ValueError):
            # Unreadable or malformed Linux settings take the missing-key default.
            enabled = 0
        # GetPrivateProfileInt's fallback is 2, which the Windows reader maps to 0.
        if enabled not in (0, 2):
            return True
        with self._lock:
            for kind in (11, 12):
                handle = self._module_registry.modules.get(kind)
                if handle is not None:
                    self._module_command_locked(ModuleCommand.STOP, handle, 0)
        return False

    def _start_desktop_eye_monitor(self, resources):
        stop = threading.Event()
        self.desktop_eye_enabled_at_start = self._apply_desktop_eye_setting()

        def monitor():
            enabled = self.desktop_eye_enabled_at_start
            while not stop.is_set():
                if enabled:
                    service = self.service
                    power = getattr(service, 'desktop_eye_power', None)
                    if power is not None and service.state.value == self.ready_state:
                        def cancelled():
                            return (stop.is_set() or self.service is not service
                                    or service.state.value != self.ready_state)
                        power.signal(cancelled)
                # The desktop delay starts after the synchronous HID exchange.
                if stop.wait(_DESKTOP_EYE_POLL_SECONDS):
                    break
                enabled = self._apply_desktop_eye_setting()

        worker = threading.Thread(target=monitor, name='SRanipal desktop eye settings')
        worker.start()
        resources.callback(worker.join)
        resources.callback(stop.set)

    def start(self, master_port, alive_port):
        if self.ports is not None:
            raise RuntimeError("Runtime host already started")
        host = self
        callback_ports = {}
        camera_versions = tuple(name for module, name in ((15, "lip"), (10, "lip-v1")) if module in self.module_types)
        if not camera_versions and 9 in self.module_types:
            camera_versions = ("lip", "lip-v1")

        registry = self._module_registry

        class ClientContext:
            def __init__(self):
                self.eye_read = None
                self.registration_epoch = None
                from .facial_snapshot import FacialSnapshot
                self.lip_preview = FacialSnapshot()

            @property
            def facial_snapshot_supported(self):
                return {9, 15}.issubset(host.module_types)

            @property
            def eye_snapshot_supported(self):
                return 11 in host.module_types

            def _snapshot_access(self, process_id, kind, handle):
                if not registry.context_active or self.registration_epoch != registry.output_generation(kind)[0]:
                    return -2
                if registry.modules.get(kind) != handle:
                    return 1011
                if registry.states.get(handle) != 2 or process_id not in registry.owners[handle]:
                    return -1
                return 0

            def eye_image_capability(self, process_id, camera_id):
                from .eye_snapshot import latest_file
                with host._lock:
                    status = self._snapshot_access(process_id, 11, camera_id)
                    if status or host._running_module_state(11) != 2:
                        return status or 13, False
                    if host.wearable_only or 14 not in host.module_types:
                        return 0, False
                    if host._hosted_eye is not None:
                        return 0, True
                    frame = latest_file(host._eye_file_since)
                    if frame is None or frame.auxiliary is None:
                        return 13, False
                    return 0, not frame.wearable_only

            def eye_snapshot(self, process_id, camera_id, predictor_id):
                from .eye_snapshot import current_body, latest_file
                with host._lock:
                    kind = 11 if predictor_id == 0xffff else 14
                    status = self._snapshot_access(process_id, 11, camera_id)
                    if not status and kind == 14:
                        status = self._snapshot_access(process_id, 14, predictor_id)
                    if status:
                        return status, b''
                    if (host._running_module_state(11) != 2
                            or (kind == 14 and (camera_id, predictor_id) not in registry.links)):
                        return 13, b''
                    if host._hosted_eye is not None:
                        # The SDK keeps its predictor handle across a fallback.
                        # Use the replacement camera's measurements until its
                        # image predictor can publish again.
                        if host.wearable_only:
                            kind = 11
                        body = current_body(host._hosted_eye, kind)
                    else:
                        frame = latest_file(host._eye_file_since)
                        if frame is None:
                            return 13, b''
                        body = bytes(frame.data) + (frame.auxiliary or b'')
                    return (0, body) if body is not None else (13, b'')

            def facial_snapshot(self, process_id, camera_id, predictor_id):
                from .facial_snapshot import file_snapshot
                from .frames import frame_directory
                with host._lock:
                    epoch, output_generation = registry.output_generation(15)
                    if not registry.context_active or self.registration_epoch != epoch:
                        return -2, b''
                    modules = registry.modules
                    if modules.get(9) != camera_id or modules.get(15) != predictor_id:
                        return 1011, b''
                    owners, states = registry.owners, registry.states
                    if any(states.get(i) != 2 or process_id not in owners[i] for i in (camera_id, predictor_id)):
                        return -1, b''
                    if (camera_id, predictor_id) not in registry.links:
                        return 13, b''
                    if host.external_face_input:
                        if not host._fresh_facial_input():
                            return 13, b''
                        directory = host._facial_input_client.directory
                    else:
                        if host._running_module_state(15) != 2:
                            return 13, b''
                        directory = frame_directory()
                    if host._hosted_facial is None:
                        body = file_snapshot(directory)
                    else:
                        generation = (host._face_generation, output_generation, registry.output_generation(9))
                        body = self.lip_preview.read(directory, generation, host._hosted_facial.read(15))
                    return (0, body) if body is not None else (13, b'')

            def create_module(self, module_type):
                with host._lock:
                    if not registry.context_active:
                        return -2, -(1 << 31)
                    if module_type not in host.module_types:
                        if host.wearable_only and module_type in (12,14):
                            return 1018, -(1 << 31)  # NOT_SUPPORTED in wearable-only mode.
                        # The installer registers type 13 by name but omits its factory DLL.
                        if module_type == 13:
                            return -1, -(1 << 31)
                        return 1, -(1 << 31)
                    if not host._module_available(module_type):
                        return 1023, -(1 << 31)
                    existed = module_type in registry.modules
                    status, handle = registry.create(module_type)
                    engine = host._engine(module_type)
                    if not status and not existed and engine is not None:
                        engine.create(module_type, handle)
                    return status, handle

            def module_command(self, command, module_id, *, process_id=0):
                with host._lock:
                    return host._module_command_locked(command, module_id, process_id)

            def link_modules(self, source, destination, mode):
                with host._lock:
                    status = registry.link(source, destination, mode)
                    if status:
                        return status
                    if host._hosted_eye is not None and registry.modules.get(11) == source:
                        host._hosted_eye.link(source, destination, mode != -1)
                    if host._hosted_facial is not None and registry.modules.get(9) == source:
                        host._hosted_facial.link(source, destination, mode != -1)
                    return 0

            def create_context(self, name, option):
                with host._lock:
                    if not registry.context_active and host.service is not None and host.service_state != host.ready_state:
                        if not host.external_face or not host._module_available(9):
                            return -2
                    registry.create_context()
                    self.registration_epoch = registry.output_generation(15)[0]
                    host._contexts.add(self)
                return 0

            def gaze_parameter(self, module_id, parameter, value):
                with host._lock:
                    if not registry.context_active:
                        return -2, 0.0
                    if module_id not in registry.states:
                        return 1011, 0.0
                    if registry.modules.get(11) != module_id or parameter != 2:
                        return 1, 0.0
                    if host._hosted_eye is not None:
                        try:
                            if value is None:
                                return 0, host._hosted_eye.get_sensitivity()
                            host._hosted_eye.set_sensitivity(value)
                            return 0, 0.0
                        except ValueError:
                            return 1, 0.0
                    runtime = getattr(host.service, "runtime", None)
                if runtime is None:
                    return 13, 0.0
                try:
                    if value is None:
                        return 0, runtime.get_gaze_sensitivity()
                    runtime.set_gaze_sensitivity(value)
                    return 0, 0.0
                except ValueError:
                    return 1, 0.0
                except RuntimeError:
                    return 13, 0.0

            def calibration(self, module_id, parameter, handle, values):
                from .calibration_control import CalibrationHandleError, CalibrationNotInitializedError
                with host._lock:
                    if not registry.context_active:
                        return -2, 0
                    if module_id not in registry.states:
                        return 1011, 0
                    if registry.modules.get(11) != module_id or not 4 <= parameter <= 12:
                        return 1, 0
                    control = getattr(host.service, "calibration_control", None)
                    if control is None or host.service_state != host.ready_state:
                        return 1025, 0
                try:
                    if parameter == 4:
                        return 0, control.initial()
                    if parameter == 5:
                        control.release(handle)
                    elif parameter == 6:
                        result = control.result(handle, consume=True)
                        if result is None:
                            return 13, 0
                        if result.outcome != "acknowledged" or result.htc_error is None:
                            return 319, 0
                        return result.htc_error, 0
                    else:
                        payload = values[0] if parameter == 7 else values if parameter == 10 else None
                        control.send(handle, parameter, payload)
                    return 0, 0
                except CalibrationHandleError:
                    return 1025, 0
                except CalibrationNotInitializedError:
                    return -2, 0
                except ValueError:
                    return 1, 0
                except RuntimeError:
                    return 1017, 0

            def get_clock_words(self, module_id, parameter):
                from .clock_encoding import encode_clock_words, linux_sdk_clock
                with host._lock:
                    if not registry.context_active:
                        return -2, 0, 0
                    if module_id not in registry.states:
                        return 1011, 0, 0
                    if registry.modules.get(11) != module_id or parameter != 16:
                        return 1, 0, 0
                    if host.service_state != host.ready_state:
                        return 1023, 0, 0
                    try:
                        micros = linux_sdk_clock(clock_ns=host.service.clock_ns,backend=host.tracking_numeric_backend)
                    except (OSError, ValueError):
                        return 13, 0, 0
                    return 0, *encode_clock_words(micros,backend=host.tracking_numeric_backend)

            def set_bool(self, module_id, parameter, value):
                with host._lock:
                    if not registry.context_active:
                        return -2
                    if module_id not in registry.states:
                        return 1011
                    if module_id in (registry.modules.get(12), registry.modules.get(14)) and parameter == 0:
                        if value not in (0,1):
                            return 1
                        runtime = getattr(host.service, "runtime", None)
                        if host.service_state != host.ready_state or runtime is None:
                            return 1023
                        try:
                            kind = 12 if registry.modules.get(12)==module_id else 14
                            if host._hosted_eye is not None:
                                host._hosted_eye.set_bypass(kind, bool(value))
                            else:
                                runtime.set_prediction_bypass(kind,bool(value))
                        except RuntimeError:
                            return 13
                        host._prediction_bypass[kind] = bool(value)
                        return 0
                    if registry.modules.get(11) != module_id or parameter != 15 or value not in (0,1):
                        return 1
                    if host.service_state != host.ready_state:
                        return 1023
                    requests = host.service.timesync_requests
                return requests.request_status()

            def get_bool(self, module_id, parameter):
                with host._lock:
                    if not registry.context_active:
                        return -2, False
                    if module_id not in registry.states:
                        return 1011, False
                    if registry.modules.get(11) != module_id:
                        return 1, False
                    if parameter == 14:
                        return 0, host.service_state == host.ready_state
                    if parameter != 13:
                        return 1, False
                    runtime = getattr(host.service, "runtime", None)
                    if runtime is None or host.service_state != host.ready_state:
                        return 1023, False
                try:
                    return 0, runtime.is_user_calibration_needed()
                except RuntimeError:
                    return 13, False

            def output_fields(self, module_id, fields, *, sizes_only=False, sequence=None):
                from .frames import EYE_PREDICTION_END
                from .live_readout import DEFAULT_MAX_AGE_NS
                with host._lock:
                    pending, self.eye_read = self.eye_read, None
                    if not registry.context_active:
                        return -2, ()
                    if module_id not in registry.states:
                        return 1011, ()
                    # API.dll distinguishes the logical lifecycle from missing
                    # producer data: size queries reject only state zero, while
                    # data reads require state two. Both gates return -1.
                    # See runtime-output-lifecycle-conformance.json.
                    state = registry.states[module_id]
                    if state == 0 or (not sizes_only and state != 2):
                        return -1, ()
                    kind = registry.kind_for_handle(module_id)
                    supported = _OUTPUT_SIZES.get(kind, {})
                    if any(field not in supported for field in fields):
                        return 1, ()
                    if sizes_only:
                        return 0, tuple(supported[field] for field in fields)
                    if host.external_face_input and kind in (9, 10, 15):
                        # Registration can precede data. Hosted outputs require
                        # a fresh raw packet from the accepted physical source.
                        if not host._fresh_facial_input():
                            return 13, ()
                    elif host._running_module_state(kind) != 2:
                        return 13, ()
                    generation = host._eye_generation if kind in (11,12,14) else host._face_generation
                    lifecycle = registry.read_revision
                    if host._hosted_facial is not None and kind in (9,10,15):
                        snapshot = host._hosted_facial.read(kind)
                        if snapshot is None or any(len(snapshot.fields[field]) != supported[field] for field in fields):
                            return 13, ()
                        return 0, tuple(snapshot.fields[field] for field in fields)
                    if host._hosted_eye is not None and kind in (11,12,14):
                        if pending is not None and sequence == pending[0] and pending[2:] != (lifecycle,generation):
                            return 13, ()
                        continuation = ((kind == 11 and fields == [1,2]) or
                            (kind in (12,14) and fields in ([2,3,0],[2,3,0,1])
                             and (registry.modules.get(11),module_id) in registry.links))
                        bundle = (pending[1] if pending is not None and sequence == pending[0]
                                  and continuation else host._hosted_eye.read_bundle())
                        snapshot = bundle.get(kind)
                        if snapshot is None or any(len(snapshot.fields[field]) != supported[field] for field in fields):
                            return 13, ()
                        if kind == 11 and fields == [3] and sequence is not None:
                            self.eye_read = ((sequence+1)&0xffff, bundle, lifecycle, generation)
                        return 0, tuple(snapshot.fields[field] for field in fields)
                eye = kind in (11, 12, 14)
                if eye:
                    needs_aux = (0 in fields or 3 in fields) if kind == 11 else any(f in (0, 1) for f in fields)
                else:
                    needs_aux = (0 if kind == 9 else 1) in fields
                # GetEyeData reads camera field 3, then metadata or linked predictor fields.
                # Keep the second half of this SDK call on the first publication.
                continuation = ((kind == 11 and fields == [1, 2]) or
                                (kind in (12, 14) and fields in ([2, 3, 0], [2, 3, 0, 1])
                                 and (registry.modules.get(11), module_id) in registry.links))
                if pending is not None and sequence == pending[0] and pending[2:] != (lifecycle, generation):
                    # Destruction may already have removed the camera/link used
                    # to recognize a continuation. Never turn that interrupted
                    # multi-call read into a successful fresh predictor read.
                    return 13, ()
                if pending is not None and sequence == pending[0] and continuation:
                    frame = pending[1]
                    if time.monotonic_ns() - frame.published_monotonic_ns > DEFAULT_MAX_AGE_NS:
                        return 13, ()
                else:
                    try:
                        frame = _read_output_frame(kind, needs_aux, camera_versions)
                    except (RuntimeError, OSError, ValueError):
                        return 13, ()
                if frame is None or (needs_aux and frame.auxiliary is None):
                    return 13, ()
                if eye:
                    if kind == 14 and 0 in fields and len(frame.auxiliary) != EYE_PREDICTION_END:
                        return 13, ()
                    parts = _eye_output_parts(kind, frame)
                    if any(len(parts[field]) != supported[field] for field in fields):
                        return 13, ()
                else:
                    parts = _lip_output_parts(kind, frame)
                with host._lock:
                    current = host._eye_generation if eye else host._face_generation
                    if (generation != current or host._running_module_state(kind) != 2
                            or lifecycle != registry.read_revision
                            or not registry.context_active
                            or registry.states.get(module_id) != 2):
                        return 13, ()
                    if kind == 11 and fields == [3] and sequence is not None:
                        self.eye_read = ((sequence + 1) & 0xffff, frame, lifecycle, generation)
                return 0, tuple(parts[field] for field in fields)

            def get_module_info(self, module_id):
                from .runtime_protocol import ModuleInfo
                with host._lock:
                    if registry.context_active and module_id in registry.states:
                        record = bytearray(20)
                        kind = registry.kind_for_handle(module_id)
                        state = registry.states[module_id]
                        if state == 2:
                            state = host._running_module_state(kind)
                        if kind in _OUTPUT_SIZES:
                            struct.pack_into('<H', record, 12, callback_port(kind))
                        record[4] = state
                        return 0, ModuleInfo(bytes(record))
                    status = 1011 if registry.context_active else -2
                    return status, ModuleInfo(bytes(20))

            def destroy_context(self):
                with host._lock:
                    host._destroy_module_context_locked()
                    host._contexts.discard(self)
                return 0

            def detach(self):
                # A transport EOF is not wire DestroyContext. The latter calls
                # the global API teardown; closing one socket must not do so.
                with host._lock:
                    self.eye_read = None
                    host._contexts.discard(self)

        serve_requests = self._master_transport.serve_context_connection if self._master_transport else serve_context_connection
        serve_alive = self._master_transport.serve_alive_connection if self._master_transport else serve_alive_connection

        def serve_master(peer):
            context = ClientContext()
            try:
                requests = ContextRequests(context, output_codec=host._output_codec, control_codec=host._control_codec)
                serve_requests(peer, requests)
            finally:
                context.detach()

        def handler(serve):
            def accept(peer, address, server):
                try:
                    serve(peer)
                except (OSError, ValueError):
                    pass  # A single disconnected or malformed peer ends its session.
            return accept

        def running_locked(kind):
            if kind not in host.module_types:
                return False
            ready = (host.external_face and kind in (9,10,15)) or host.service_state == host.ready_state
            registry = host._module_registry
            return (ready and registry.context_active and registry.states.get(registry.modules.get(kind)) == 2
                    and (not host.external_face_input or kind not in (9,10,15) or host._fresh_facial_input()))

        def running(kind):
            with host._lock:
                return running_locked(kind)

        def generation(kind):
            with host._lock:
                producer = host._eye_generation if kind in (11,12,14) else host._face_generation
                return producer, host._module_registry.output_generation(kind)

        callback_resources = ExitStack()
        file_callbacks = None

        def native_file_callbacks():
            nonlocal file_callbacks
            if file_callbacks is None:
                from .rust_file_callback import RustFileCallbacks
                file_callbacks = RustFileCallbacks()
            return file_callbacks

        if self.callback_backend == 'rust' and any(self._engine(kind) is None for kind in self.module_types):
            native_file_callbacks()  # Check the file reader ABI before publishing ports.

        def start_endpoint(endpoint, resources):
            thread = threading.Thread(target=endpoint.run)
            thread.start()
            resources.callback(thread.join)
            resources.callback(endpoint.stop)

        def bind(port, serve):
            if self._master_transport is not None:
                return self._master_transport.bind_endpoint(port, handler(serve), backlog=_Endpoint.request_queue_size)
            return _Endpoint(port, handler(serve))

        def callback_port(kind):
            # Called under the host lock. The Windows client accepts four-digit ports.
            if kind in callback_ports:
                return callback_ports[kind]
            def subscribe(peer):
                with host._lock:
                    registry = host._module_registry
                    token = registry.output_generation(kind)[0], registry.modules.get(kind)
                    if token[1] is None:
                        return
                    engine = host._engine(kind)
                    publications = engine.callback_publications(kind) if engine is not None else None
                    files = native_file_callbacks() if publications is None and host.callback_backend == 'rust' else None
                def lifetime():
                    with host._lock:
                        registry = host._module_registry
                        return (registry.context_active and token[1] is not None and
                                token == (registry.output_generation(kind)[0], registry.modules.get(kind)))
                if host.callback_backend == 'rust':
                    if publications is not None:
                        publications.serve_peer(peer, lambda: running(kind))
                        return
                    last_generation = None
                    revision = 0

                    def file_state():
                        # Producer and module generations can advance independently.
                        # Snapshot both under the same lock as the module lifetime.
                        nonlocal last_generation, revision
                        with host._lock:
                            registry = host._module_registry
                            epoch, module_generation = registry.output_generation(kind)
                            alive = registry.context_active and token == (epoch, registry.modules.get(kind))
                            producer = host._eye_generation if kind in (11,12,14) else host._face_generation
                            current = producer, module_generation
                            if current != last_generation:
                                revision += 1
                                last_generation = current
                            return alive, alive and running_locked(kind), revision

                    files.serve_peer(peer, kind, camera_versions, file_state)
                    return
                _serve_subscriber(peer, kind, running, camera_versions, generation=generation,
                                  publications=publications, lifetime=lifetime)
            for port in range(9000, 10000):
                try:
                    endpoint = bind(port, subscribe)
                except OSError as error:
                    if error.errno != errno.EADDRINUSE:
                        raise
                    continue
                with ExitStack() as opening:
                    opening.enter_context(endpoint)
                    try:
                        start_endpoint(endpoint, opening)
                    except (OSError, RuntimeError):
                        # Report the callback as unavailable. A later module-info
                        # request can retry on the same port and master connection.
                        return 0
                    callback_resources.callback(opening.pop_all().close)
                callback_ports[kind] = port
                return port
            return 0

        with ExitStack() as resources:
            # Stop master request threads before releasing their callback listeners.
            resources.enter_context(callback_resources)
            bindings = ((master_port,serve_master),(alive_port,serve_alive))
            bound = {serve:resources.enter_context(bind(port,serve))
                     for port,serve in sorted(bindings,key=lambda binding: binding[0] == 0)}
            endpoints = (bound[serve_master],bound[serve_alive])
            for endpoint in endpoints:
                start_endpoint(endpoint, resources)
            ports = tuple(endpoint.server_address[1] for endpoint in endpoints)
            if self.announce:
                family = "eye" if 11 in self.module_types else "lip"
                announce_ports = self._master_transport.announce if self._master_transport else _announce_ports
                resources.enter_context(announce_ports(family, ports))
            if self.external_face_input:
                from .facial_input import FacialInputClient
                client = FacialInputClient(self._facial_input_received,
                                           on_disconnect=self._facial_input_disconnected)
                resources.callback(client.close)
                self._facial_input_client = client
                self._accept_facial_inputs = True
                client.start()
            if self._desktop_eye_settings is not None:
                self._start_desktop_eye_monitor(resources)
            self.ports = ports
            self._resources = resources.pop_all()
        return self.ports

    def close(self):
        with self._lock:
            self._accept_facial_inputs = False
        self._resources.close()
        self.ports = None
        with self._lock:
            self._destroy_module_context_locked()
