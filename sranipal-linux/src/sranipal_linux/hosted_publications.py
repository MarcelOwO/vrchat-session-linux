"""Fan out committed module snapshots without doing socket I/O on the producer."""
from collections import deque
from contextlib import contextmanager
from threading import Condition, Lock


class HostedPublications:
    # A slow socket can miss old events. A fast socket should see every Process
    # publication, including successive results with identical SDK metadata.
    queue_depth = 16

    def __init__(self):
        self._condition = Condition()
        self._subscribers = {}
        self._latest = None
        self._generation = 0

    def publish(self, snapshot):
        with self._condition:
            self._latest = snapshot
            for pending in self._subscribers.values():
                pending.append(snapshot)
            if self._subscribers:
                self._condition.notify_all()

    def invalidate(self):
        """Retire pending and in-flight reads from the prior output lifetime."""
        with self._condition:
            self._generation += 1
            self._latest = None
            for pending in self._subscribers.values():
                pending.clear()
            self._condition.notify_all()

    def close(self):
        self.invalidate()

    def is_current(self, generation):
        with self._condition:
            return generation == self._generation

    @contextmanager
    def subscribe(self):
        pending = deque(maxlen=self.queue_depth)
        with self._condition:
            if self._latest is not None:
                pending.append(self._latest)
            self._subscribers[id(pending)] = pending

        def read(timeout):
            with self._condition:
                if not pending:
                    self._condition.wait(timeout)
                if pending:
                    return self._generation, pending.popleft()
                return None

        try:
            yield read
        finally:
            with self._condition:
                del self._subscribers[id(pending)]


class NativeModulePublications:
    """Keep the latest snapshot by reference. Frame it once while peers are attached."""

    def __init__(self, kind):
        self.kind = kind
        self._lock = Lock()
        self._latest = None
        self._hub = None
        self._peers = 0
        self._closed = False

    def publish(self, snapshot):
        with self._lock:
            if not self._closed:
                self._latest = snapshot
                if self._hub is not None:
                    self._hub.publish(snapshot)

    def invalidate(self):
        with self._lock:
            self._latest = None
            if self._hub is not None:
                self._hub.invalidate()

    def close(self):
        with self._lock:
            self._closed = True
            self._latest = None
            if self._hub is not None:
                self._hub.close()
                self._hub = None

    def serve_peer(self, peer, ready):
        from .rust_callback_hub import RustCallbackHub
        with self._lock:
            if self._closed:
                return
            if self._hub is None:
                hub = RustCallbackHub(self.kind)
                if self._latest is not None:
                    hub.publish(self._latest)
                self._hub = hub
            hub = self._hub
            self._peers += 1
        try:
            hub.serve_peer(peer, ready)
        finally:
            with self._lock:
                self._peers -= 1
                if self._peers == 0 and self._hub is hub:
                    self._hub = None
                    hub.close()


def module_publications(kind, backend):
    if backend == 'rust':
        return NativeModulePublications(kind)
    if backend == 'python':
        return HostedPublications()
    raise ValueError(f'Unknown SDK callback backend {backend!r}')
