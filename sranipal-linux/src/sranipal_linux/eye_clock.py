"""Scheduling policy for the streaming eye service, independent of USB I/O."""
import os


class PythonEyeClock:
    backend = 'python'

    @staticmethod
    def begin(next_sync, pending, now, new_token, waiting):
        if new_token is not None:
            pending = (new_token, 0)
        if not waiting:
            pending = None
        due = pending is not None or next_sync is None or now >= next_sync
        return pending, due

    @staticmethod
    def finish(next_sync, pending, outcome, now, interval, limit):
        if outcome == 'not-submitted':
            completion = (pending[0], 13) if pending is not None else None
            return next_sync, None, completion

        completion = None
        if pending is not None:
            token, previous_attempts = pending
            attempts = previous_attempts + 1
            if outcome in ('accepted', 'slow'):
                completion = (token, 0)
            elif attempts >= limit:
                completion = (token, -1)
            pending = (token, attempts) if completion is None else None
        return now + interval, pending, completion

    @staticmethod
    def gate(has_offset, selected_after_us, now_us, max_age):
        if not has_offset:
            return 'unsynchronized'
        if max_age is not None and (selected_after_us is None or
                not 0 <= now_us - selected_after_us <= max_age * 1e6):
            return 'stale'
        return 'allow'

    @staticmethod
    def pump_action(streaming, poll_due, now, deadline):
        if now >= deadline:
            return 'wait'
        return 'sync' if streaming and not poll_due else 'poll'


def create_eye_clock(backend=None):
    backend = os.environ.get('SRANIPAL_LINUX_EYE_CLOCK', 'python') if backend is None else backend
    if backend == 'python':
        return PythonEyeClock()
    if backend == 'rust':
        from .rust_eye_clock import RustEyeClock
        return RustEyeClock()
    raise ValueError('SRANIPAL_LINUX_EYE_CLOCK must be python or rust')
