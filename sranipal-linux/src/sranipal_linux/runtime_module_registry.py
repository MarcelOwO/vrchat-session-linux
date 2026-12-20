"""Process-wide ViveSR module identities and PID-based start ownership.

This is the logical API lifecycle only. The host supplies availability checks,
plugin work and synchronization; no operation here opens a device or transport.
The state transitions follow the retained API.dll assembly documented in
``evidence/sdk-lifecycle-owner-analysis.json``. Ownership is a set of nonzero
process IDs, not a count of starts, SDK versions or client connections.
"""

import os

from .runtime_protocol import ModuleCommand


class RuntimeModuleRegistry:
    """One global API context, protected by the calling host's lock.

    Public dictionaries and the link set keep their identities across a global
    reset. ``revision`` tracks every mutation. ``read_revision`` tracks changes
    that invalidate an output read, including ID reuse in a fresh context.
    Another PID joining or leaving a running module preserves an in-flight read.
    ``output_generation(kind)`` tracks only that module's output lifetime, so
    joins and departures of owners do not repeat a running module's callbacks.
    Hardware readiness must remain separate from these requested module states.
    """

    backend = 'python'

    def __init__(self):
        self.context_active = False
        self.modules = {}
        self.states = {}
        self.owners = {}
        self.links = set()
        self.revision = 0
        self._read_revision = 0
        self._next_id = 0
        self._output_epoch = 0
        self._output_generations = {}

    def close(self):
        """The reference backend owns no native resources."""

    def output_generation(self, kind):
        return self._output_epoch, self._output_generations.get(kind, 0)

    @property
    def read_revision(self):
        return self._read_revision

    def _lifecycle_changed(self):
        self.revision += 1
        self._read_revision += 1

    def _invalidate_output(self, kind):
        self._output_generations[kind] = self._output_generations.get(kind, 0) + 1

    def create_context(self):
        if not self.context_active:
            self.context_active = True
            self._lifecycle_changed()
        return 0

    def destroy_context(self):
        self.context_active = False
        self.modules.clear()
        self.states.clear()
        self.owners.clear()
        self.links.clear()
        self._next_id = 0
        self._lifecycle_changed()
        self._output_epoch += 1
        self._output_generations.clear()
        return 0

    def create(self, kind):
        if not self.context_active:
            return -2, -(1 << 31)
        if kind in self.modules:
            return 0, self.modules[kind]
        # Runtime request fields carry a signed 16-bit handle. Do not wrap one
        # onto an existing identity even if a long-lived host exhausts them.
        if self._next_id > 32767:
            return 1, -(1 << 31)
        handle = self._next_id
        self._next_id += 1
        self.modules[kind] = handle
        self.states[handle] = 0
        self.owners[handle] = set()
        self._lifecycle_changed()
        return 0, handle

    def kind_for_handle(self, handle):
        return next((kind for kind, value in self.modules.items() if value == handle), None)

    def link(self, source, destination, mode):
        if not self.context_active:
            return -2
        if source not in self.states or destination not in self.states:
            return 1011
        if mode not in (-1, 0, 1):
            return 1013
        if self.states[source] == 0 or self.states[destination] == 0:
            return 1014
        kinds = self.kind_for_handle(source), self.kind_for_handle(destination)
        if kinds not in ((11, 12), (11, 14), (9, 10), (9, 15)):
            return 1
        edge = source, destination
        present = edge in self.links
        if mode == -1 and present:
            self.links.remove(edge)
            self._lifecycle_changed()
        elif mode != -1 and not present:
            self.links.add(edge)
            self._lifecycle_changed()
        return 0

    def command(self, command, handle, process_id=0):
        if not self.context_active:
            return -2
        if handle not in self.states:
            return 1011
        if type(process_id) is not int or not 0 <= process_id <= 0xffffffff:
            raise ValueError('Expected an unsigned 32-bit process ID')
        state = self.states[handle]
        owners = self.owners[handle]
        previous_owners = owners.copy()
        if command == ModuleCommand.INITIALIZE:
            if state not in (0, 1, 4):
                return 1021
            self.states[handle] = 1
        elif command == ModuleCommand.START:
            if state not in (1, 2, 3):
                return 1021
            self.states[handle] = 2
            if process_id:
                owners.add(process_id)
        elif command == ModuleCommand.STOP:
            if state not in (2, 3):
                return 1021
            if state == 2:
                self.states[handle] = 3
                if process_id:
                    owners.discard(process_id)
                    if owners:
                        self.states[handle] = 2
                # PID zero bypasses the owner tree and forces the worker stop;
                # its existing nonzero owner keys deliberately remain present.
        elif command == ModuleCommand.RELEASE:
            if state not in (3, 4):
                return 1021
            self.states[handle] = 4
        elif command == ModuleCommand.DESTROY:
            kind = self.kind_for_handle(handle)
            del self.modules[kind]
            del self.states[handle]
            del self.owners[handle]
            self.links.difference_update(edge for edge in tuple(self.links) if handle in edge)
            self._lifecycle_changed()
            self._invalidate_output(kind)
            return 0
        else:
            return 1
        if self.states[handle] != state:
            self._lifecycle_changed()
            self._invalidate_output(self.kind_for_handle(handle))
        elif owners != previous_owners:
            self.revision += 1
        return 0


def runtime_registry_backend(backend=None):
    if backend is None:
        backend = os.environ.get('SRANIPAL_LINUX_RUNTIME_REGISTRY', 'python')
    if backend == 'rust':
        from .rust_runtime_registry import library
        library()
    elif backend != 'python':
        raise ValueError('SRANIPAL_LINUX_RUNTIME_REGISTRY must be python or rust')
    return backend


def create_runtime_registry(backend=None):
    if runtime_registry_backend(backend) == 'rust':
        from .rust_runtime_registry import RustRuntimeModuleRegistry
        return RustRuntimeModuleRegistry()
    return RuntimeModuleRegistry()
