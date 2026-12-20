"""VIVE Pro Eye desktop power exchange, scoped to one verified headset."""
from contextlib import contextmanager
import hmac
import re
import threading
import time

from .eye_discovery import DiscoveryError, discover_eye_status_hid, select_eye_hid
from .eye_hid import build_keepalive, build_status_request, parse_status
from .hid_control import HidDisconnected, LinuxHid


@contextmanager
def open_status_hid(port, serial):
    selected = select_eye_hid(discover_eye_status_hid(), usb_topology=port)
    with LinuxHid(selected.node, writable=True) as hid:
        hid.require_usb_port(port)
        hid.require_status_usage()
        if not hmac.compare_digest(serial, hid.serial_bytes()):
            raise ValueError('HTC control serial changed at the selected port')
        yield hid


class _Cancelled(Exception):
    pass


class DesktopEyePower:
    """Run startup and enabled monitor calls serially, with fresh HID input queues."""

    def __init__(self, port, serial, *, clock=time.monotonic, opener=open_status_hid):
        self.port = port
        self._serial = serial
        self._clock = clock
        self._open = opener
        self._exchange = threading.Lock()
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._stats = dict(valid_status_reports=0, ignored_reports=0, status_requests_sent=0,
                           keepalive_responses_sent=0, power_exchanges=0, last_power_result=None,
                           info_version=-1, info_latched=False, info_byte_22=None)
        self._codes = {}
        self._outcomes = {phase: dict(attempts=0, successes=0, last_result=None)
                          for phase in ('startup', 'discovery', 'periodic')}

    def status_snapshot(self):
        with self._lock:
            return dict(self._stats, status_codes=self._codes.copy(),
                        power_results_by_phase={k: v.copy() for k, v in self._outcomes.items()})

    def _send(self, hid, report, counter, check):
        check()
        hid.send_feature(report)
        with self._lock:
            self._stats[counter] += 1

    def _next_status(self, hid, check):
        deadline = self._clock() + 10.
        while True:
            check()
            now = self._clock()
            if now >= deadline:
                raise TimeoutError('Timed out waiting for an HTC eye-control report')
            report = hid.read(min(deadline, now + .1))
            if report is None:
                continue
            try:
                status = parse_status(report).status
            except (TypeError, ValueError):
                with self._lock:
                    self._stats['ignored_reports'] += 1
                # The original starts a fresh ten-second read after an unrelated report.
                deadline = self._clock() + 10.
                continue
            with self._lock:
                self._stats['valid_status_reports'] += 1
                key = str(status)
                self._codes[key] = self._codes.get(key, 0) + 1
            return report, status

    def _signal(self, check):
        check()
        with self._open(self.port, self._serial) as hid:
            check()
            try:
                info = hid.read_eye_info()
            except HidDisconnected:
                raise
            except OSError:
                # On an opened interface Windows parses the zero-initialized
                # fields even if HidD_GetFeature did not fill its buffer.
                info = bytes(64)
            suffix = info[12:15][::-1].hex()
            digits = re.match('[0-9]+', suffix)
            with self._lock:
                self._stats.update(info_version=int(digits[0]) if digits else 0,
                                   info_latched=True, info_byte_22=info[22])

        check()
        with self._open(self.port, self._serial) as hid:
            self._send(hid, build_status_request(), 'status_requests_sent', check)
            for _ in range(10):
                report, _status = self._next_status(hid, check)

        # The driver enumerates the control interface again before its reply.
        check()
        with self._open(self.port, self._serial) as hid:
            self._send(hid, build_keepalive(self._serial, report), 'keepalive_responses_sent', check)

        check()
        with self._open(self.port, self._serial) as hid:
            self._send(hid, build_status_request(), 'status_requests_sent', check)
            for _ in range(10):
                _, status = self._next_status(hid, check)
                if status:
                    return 0 if status == 1 else 1
            return 4

    def signal(self, cancelled, *, phase='periodic'):
        if phase not in self._outcomes:
            raise ValueError(f'Unknown desktop eye power phase: {phase}')

        def check():
            if self._closed.is_set() or cancelled():
                raise _Cancelled

        with self._exchange:
            if self._closed.is_set() or cancelled():
                return None
            result = None
            try:
                result = self._signal(check)
            except _Cancelled:
                return None
            except (OSError, DiscoveryError, ValueError):
                result = 2
                if phase == 'startup':
                    raise
            finally:
                if result is not None:
                    with self._lock:
                        self._stats['last_power_result'] = result
                        self._stats['power_exchanges'] += 1
                        outcome = self._outcomes[phase]
                        outcome['attempts'] += 1
                        outcome['successes'] += int(result == 0)
                        outcome['last_result'] = result
            return result

    def close(self):
        self._closed.set()
        # A retained host may be polling the previous service during reconnect.
        # Release its last descriptor before another acquisition can begin.
        with self._exchange:
            pass
