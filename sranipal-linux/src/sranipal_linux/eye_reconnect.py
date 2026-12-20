"""Identity and retry decisions for one eye-service supervisor."""
from .eye_discovery_backend import eye_discovery_backend


class PythonEyeReconnect:
    def __init__(self, learn, limit, interval):
        self.learn = learn
        self.limit = limit
        self.interval = interval
        self.identity = None
        self.attempts = 0

    def snapshot(self):
        return self.attempts, self.identity

    def bind(self, sysfs_name, serial, hid_port, hid_serial):
        if not self.learn or self.identity is not None:
            raise RuntimeError('Eye reconnect identity is already fixed')
        if not isinstance(serial, str) or not serial or not serial.isascii() or '\0' in serial or len(serial) > 4096:
            raise ValueError('Cannot bind reconnects without a usable unit serial')
        self.identity = (sysfs_name, serial, hid_port, hid_serial)

    def start(self, stopped, require_fresh, remaining):
        if stopped:
            return 2 if require_fresh else 0
        if remaining is not None and remaining <= 0:
            raise TimeoutError('Reconnect duration expired before recovery')
        return None

    def retry(self, remaining):
        if (self.learn and self.identity is None) or (self.limit and self.attempts >= self.limit):
            return None
        if remaining is not None and remaining <= 0:
            return None
        self.attempts += 1
        return self.interval if remaining is None else min(self.interval, remaining)

    def close(self):
        pass


def create_eye_reconnect(learn, limit, interval):
    if eye_discovery_backend() == 'rust':
        from .rust_eye_reconnect import RustEyeReconnect
        return RustEyeReconnect(learn, limit, interval)
    return PythonEyeReconnect(learn, limit, interval)
