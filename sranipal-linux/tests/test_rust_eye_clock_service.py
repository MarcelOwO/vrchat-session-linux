"""Run the Python and Rust eye clock policies on identical simulated USB timelines."""
import ctypes as C
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.eye_service import EyeService, EyeServiceState
from sranipal_linux.frames import EyeDataV2, publish
from sranipal_linux.time_sync import TimeSyncEstimator, sample_ctrl1_clock, sample_legacy_clock
from sranipal_linux.usb_transport import LegacyClockNotSubmitted, UsbDeadlineExpired
from test_eye_runtime import pair, packet, sample
from test_eye_service import FakeSession, Pipeline


class ClockSession(FakeSession):
    """The service and estimator are real; only the clock and device are simulated."""

    def __init__(self, backend):
        super().__init__()
        self.time_sync = TimeSyncEstimator(backend=backend)
        self.now_us = 4_000_000
        self.exchanges = deque()
        self.trace = []

    def seconds(self):
        return self.now_us / 1_000_000

    def clock_ns(self):
        return self.now_us * 1000

    def poll(self, deadline):
        self.trace.append('poll')
        return super().poll(deadline)

    def exchange(self, deadline, method):
        kind = self.exchanges.popleft()
        self.trace.append(kind)
        if kind == 'ctrl1-timeout':
            assert method == 'ctrl1'
            self.now_us = round(deadline * 1_000_000)
            raise OSError(errno.ETIMEDOUT, 'simulated control read timeout')
        if kind == 'not-submitted':
            error = LegacyClockNotSubmitted if method == 'legacy' else UsbDeadlineExpired
            raise error('simulated deadline before submission')
        if kind == 'legacy-uncertain':
            assert method == 'legacy'
            raise UsbDeadlineExpired('simulated unknown transfer phase')
        if kind == 'legacy-reply-timeout':
            assert method == 'legacy'
            raise TimeoutError(errno.ETIMEDOUT, 'simulated timeout after OUT')
        delay = {'instant': 0, 'fast': 2, 'slower': 1000, 'slow-rejected': 6001}[kind]
        device = self.now_us - 12_345
        self.now_us += delay
        return device

    def read_tracker_clock_ctrl1(self, deadline):
        return self.exchange(deadline, 'ctrl1')

    def read_tracker_clock_legacy(self, deadline):
        return self.exchange(deadline, 'legacy')

    def synchronize_ctrl1_clock(self, deadline, *, clock_ns):
        return sample_ctrl1_clock(self, self.time_sync, deadline, clock_ns=clock_ns)

    def synchronize_legacy_clock(self, deadline, *, clock_ns):
        return sample_legacy_clock(self, self.time_sync, deadline, clock_ns=clock_ns)

    def decode_event(self, event):
        return event.value


@contextmanager
def running(backend, *, method='ctrl1', interval=100., max_age=None):
    with patch.dict(os.environ, SRANIPAL_LINUX_EYE_CLOCK=backend):
        session = ClockSession(backend)
        service = EyeService(session, clock_method=method, sync_interval=interval, max_clock_age=max_age,
                             clock=session.seconds, clock_ns=session.clock_ns,
                             pipeline=Pipeline(), publisher=lambda frame: None)
        try:
            # An ignored selector would otherwise make this comparison a tautology.
            if service.clock_backend != backend or session.time_sync.backend != backend:
                raise AssertionError('wrong clock implementation selected')
            service.start()
            yield service, session
        finally:
            service.close()
            if hasattr(session.time_sync, 'close'):
                session.time_sync.close()


def event_timeline(check, backend):
    published = []
    with running(backend, interval=1., max_age=.5) as (service, session):
        def step(sequence, *, at=None, exchange=None, extra=()):
            if at is not None:
                session.now_us = at
            if exchange:
                session.exchanges.append(exchange)
            session.events = [*extra, packet(0x505, sample(sequence))]
            result = service.step(session.seconds() + 1.)
            published.extend(v['frame_sequence'] for v in result)
            check.assertFalse(session.exchanges, 'scheduled control transfer did not occur')
            return len(result)

        # No measurement until there is a completed, short-enough clock exchange.
        check.assertEqual(step(1, exchange='slow-rejected',
                               extra=[packet(0x508, pair(1)), packet(0x509, bytes([3])*52)]), 0)
        first_due = session.now_us + 1_000_000
        check.assertEqual(step(2, at=first_due - 1), 0)
        check.assertEqual(step(3, at=first_due, exchange='fast'), 1)
        selected_after = session.time_sync.selected_sample.host_after

        check.assertEqual(step(4, at=selected_after - 1), 0)  # negative age
        check.assertEqual(step(5, at=selected_after), 1)
        check.assertEqual(step(6, at=selected_after + 500_000), 1)
        check.assertEqual(step(7, at=selected_after + 500_001), 0)

        check.assertEqual(step(8, at=selected_after + 1_000_000, exchange='slower',
                               extra=[packet(0x508, pair(8))]), 0)
        check.assertEqual(session.time_sync.selected_sample.host_after, selected_after)
        check.assertGreater(session.time_sync.last_sample.host_after, selected_after)
        check.assertEqual(step(9, at=session.now_us + 1_000_000, exchange='instant'), 1)
        check.assertEqual([row['source_frame'] for row in service.runtime.last_publication['images']], [8, 8])
        check.assertEqual(service.runtime.latest_foveated_record, bytes([3])*52)

        counters = [service.unsynchronized_measurements, service.clock_age_dropped_measurements,
                    service.streaming_image_events, service.runtime.foveated_samples]
        check.assertEqual(counters, [2, 3, 2, 1])
        check.assertEqual(published, [3, 5, 6, 9])
        return {'frames_published': published, 'unsynchronized_gaze_drops': counters[0],
                'stale_or_negative_age_drops': counters[1], 'stereo_pairs': counters[2],
                'foveated_callbacks': counters[3], 'last_image_frames': [8, 8]}


def sdk_requests(check, backend, sdk_path):
    sdk = C.CDLL(sdk_path)
    sdk.SRanipal_UpdateTimeSync.argtypes = []
    sdk.SRanipal_UpdateTimeSync.restype = C.c_int32
    statuses = {}
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
        'SRANIPAL_LINUX_FRAME_DIR': directory, 'SRANIPAL_LINUX_HID_NODE': 'frame',
    }):
        for name in ('MASTER_PORT', 'RUNTIME_CONFIG', 'AUTOSTART'):
            os.environ.pop('SRANIPAL_LINUX_' + name, None)
        publish(EyeDataV2())
        check.assertEqual(sdk.Initial(2, None), 0)
        try:
            with running(backend) as (service, session), ThreadPoolExecutor(1) as caller:
                requests = service.enable_timesync_api(directory=directory, attempt_limit=3)
                session.exchanges.append('fast')
                service.step(session.seconds() + .01)
                def request(label, outcomes, expected):
                    session.exchanges.extend(outcomes)
                    begin = len(session.trace)
                    future = caller.submit(sdk.SRanipal_UpdateTimeSync)
                    check.assertTrue(requests.requested.wait(.3), 'SDK did not submit a request')
                    # Every transfer that consumes the deadline needs a separate
                    # step for a bulk poll before the next transfer can start.
                    for _ in range(2 * len(outcomes) + 1):
                        if not session.exchanges:
                            break
                        if not session.events:
                            sequence = service.runtime.frames_published + 1
                            session.events = [packet(0x505, sample(sequence))]
                        service.step(session.seconds() + .02)
                    check.assertFalse(session.exchanges, 'service did not use its requested attempts')
                    statuses[label] = future.result(timeout=1)
                    check.assertEqual(statuses[label], expected)
                    return session.trace[begin:]

                request('accepted', ['instant'], 0)
                selected = session.time_sync.selected_sample
                request('slow_completed', ['slow-rejected'], 0)
                check.assertEqual(session.time_sync.selected_sample, selected)
                check.assertNotEqual(session.time_sync.last_sample, selected)
                previous_due = service.next_sync
                request('deferred', ['not-submitted'], 13)
                check.assertEqual(service.next_sync, previous_due)
                before = service.runtime.frames_published
                exhaustion = request('exhausted', ['ctrl1-timeout'] * 3, -1)
                check.assertEqual(exhaustion, ['ctrl1-timeout', 'poll'] * 2 + ['ctrl1-timeout'])
                published_during_retries = service.runtime.frames_published - before
                check.assertEqual(published_during_retries, 2)
                request('retry_succeeded', ['ctrl1-timeout', 'fast'], 0)

                # Let an SDK caller abandon a request between its first and
                # second attempts. The next step must retire that token.
                request('caller_expired', ['ctrl1-timeout'], 13)
                for _ in range(2):
                    service.step(session.seconds() + .01)
                check.assertIsNone(service._timesync_pending)
                request('next_caller', ['instant'], 0)
            statuses['service_closed'] = sdk.SRanipal_UpdateTimeSync()
            check.assertEqual(statuses['service_closed'], 13)
        finally:
            check.assertEqual(sdk.Release(2), 0)
        statuses['sdk_released'] = sdk.SRanipal_UpdateTimeSync()
        check.assertEqual(statuses['sdk_released'], -2)
    return {'sdk_statuses': statuses, 'exhaustion_trace': exhaustion,
            'gaze_frames_published_between_retries': published_during_retries}


def legacy_paths(check, backend):
    report = {}
    for outcome in ('not-submitted', 'legacy-uncertain', 'legacy-reply-timeout'):
        with running(backend, method='legacy', interval=1.) as (service, session):
            session.exchanges.append('fast')
            service.step(session.seconds() + .01)
            before = session.time_sync.offset
            session.now_us += 1_000_000
            session.exchanges.append(outcome)
            if outcome == 'not-submitted':
                service.step(session.seconds() + 1.)
                check.assertEqual(service.state, EyeServiceState.STREAMING)
                check.assertEqual(session.time_sync.offset, before)
                session.exchanges.append('fast')
                service.step(session.seconds() + 1.)
                check.assertFalse(session.exchanges)
            else:
                with check.assertRaises(TimeoutError):
                    service.step(session.seconds() + 1.)
                check.assertEqual(service.state, EyeServiceState.FAILED)
                check.assertTrue(session.closed)
                with check.assertRaises(RuntimeError):
                    service.step(session.seconds() + 1.)
            report[outcome] = service.state.value
    return report


def differential(check, run, *args):
    reference = run(check, 'python', *args)
    result = run(check, 'rust', *args)
    check.assertEqual(result, reference)
    return result


class EyeClockServiceTests(unittest.TestCase):
    def test_deadlines_and_measurement_freshness(self):
        differential(self, event_timeline)

    def test_legacy_submission_boundaries(self):
        differential(self, legacy_paths)

    @unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'select the C SDK test library')
    def test_sdk_request_outcomes_and_bulk_poll_fairness(self):
        differential(self, sdk_requests, os.environ['SRANIPAL_TEST_LIBRARY'])


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['--report']:
        check = unittest.TestCase()
        print(json.dumps({
            'scope': 'EyeService.start and step with simulated USB exchanges and monotonic time, both clock schedulers and estimators, native C SDK over a temporary time-sync socket.',
            'hardware_tested': False,
            'freshness': differential(check, event_timeline),
            'legacy': differential(check, legacy_paths),
            'requests': differential(check, sdk_requests, os.environ['SRANIPAL_TEST_LIBRARY']),
        }, indent=2))
    else:
        unittest.main()
