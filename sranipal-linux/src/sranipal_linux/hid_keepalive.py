"""Explicit long-lived HTC status/keepalive worker; hardware unverified.

The caller supplies an already validated writable HID and exact serial bytes.
No request is sent until start(), and no firmware operation is implemented.
"""
from enum import Enum
import threading
import time
from .eye_hid import build_keepalive,build_status_request,parse_status
from .hid_control import HidDisconnected

class HidKeepaliveDisconnected(RuntimeError):
    """Keepalive stopped because the HID read reported disconnection."""

class KeepaliveState(str,Enum):
    NEW='new'
    RUNNING='running'
    FAILED='failed'
    STOPPED='stopped'

class HidKeepaliveWorker:
    def __new__(cls,transport,serial,*,backend=None,**kwargs):
        if cls is HidKeepaliveWorker:
            from .keepalive_backend import keepalive_backend
            if keepalive_backend(backend,preflight=False)=='rust':
                from .rust_hid_keepalive import RustHidKeepaliveWorker
                return object.__new__(RustHidKeepaliveWorker)
        return object.__new__(cls)

    def __init__(self,transport,serial,*,request_status=False,clock=time.monotonic,own_transport=False,backend=None):
        self.backend='python'
        if type(request_status) is not bool:raise ValueError('Expected explicit request-status boolean')
        if type(own_transport) is not bool:raise ValueError('Expected explicit transport ownership boolean')
        if not callable(clock):raise TypeError('Expected monotonic clock')
        build_keepalive(serial,b'\x03\xd0\x2c'+bytes(61))
        self._own_transport = own_transport
        self.transport=transport;self._serial=serial;self.request_status=request_status;self.clock=clock
        self.state=KeepaliveState.NEW;self.last_error=None
        self.valid_reports=0;self.ignored_reports=0;self.keepalives_sent=0;self.status_requests_sent=0
        self._counts_lock = threading.Lock()
        self._status_codes = {}
        self._stop=threading.Event();self._ready=threading.Event();self._thread=None

    def status_snapshot(self):
        with self._counts_lock:
            return {'valid_status_reports': self.valid_reports, 'ignored_reports': self.ignored_reports,
                    'status_requests_sent': self.status_requests_sent, 'keepalive_responses_sent': self.keepalives_sent,
                    'status_codes': dict(self._status_codes)}

    def _close_owned_transport(self):
        if self._own_transport:
            self._own_transport = False
            self.transport.close()

    def start(self):
        if self.state!=KeepaliveState.NEW:raise RuntimeError('Keepalive worker already started')
        self.state=KeepaliveState.RUNNING
        self._thread=threading.Thread(target=self._run,name='sranipal-hid-keepalive',daemon=True)
        try:self._thread.start()
        except BaseException:
            if self._thread.ident is None:
                self._thread = None
                self.state = KeepaliveState.FAILED
            raise
        return self

    def _run(self):
        try:
            if self.request_status:
                self.transport.send_feature(build_status_request())
                with self._counts_lock:
                    self.status_requests_sent += 1
            self._ready.set();next_send=0.
            while not self._stop.is_set():
                report=self.transport.read(self.clock()+.1)
                if report is None:continue
                try:
                    status = parse_status(report)
                except (TypeError, ValueError):
                    with self._counts_lock:
                        self.ignored_reports += 1
                    continue
                with self._counts_lock:
                    self.valid_reports += 1
                    code = str(status.status)
                    self._status_codes[code] = self._status_codes.get(code, 0) + 1
                now=self.clock()
                if now>=next_send and not self._stop.is_set():
                    self.transport.send_feature(build_keepalive(self._serial,report))
                    with self._counts_lock:
                        self.keepalives_sent += 1
                    next_send=self.clock()+.5
        except Exception as error:
            self.last_error=error;self.state=KeepaliveState.FAILED
        finally:
            try:
                self._close_owned_transport()
            except OSError as error:
                if self.last_error is None:
                    self.last_error = error
                    self.state = KeepaliveState.FAILED
            self._ready.set()
            if self.state!=KeepaliveState.FAILED:self.state=KeepaliveState.STOPPED

    def wait_ready(self,timeout):
        if self._thread is None:raise RuntimeError('Keepalive worker has not started')
        if not self._ready.wait(timeout):raise TimeoutError('Keepalive worker did not start')
        self.check()

    def check(self):
        if self.state==KeepaliveState.FAILED:
            if isinstance(self.last_error,HidDisconnected):raise HidKeepaliveDisconnected('HID disconnected') from self.last_error
            raise RuntimeError('HID keepalive failed') from self.last_error
        if self.state!=KeepaliveState.RUNNING:raise RuntimeError('HID keepalive is not running')

    def stop(self,timeout=1.):
        """Stop the worker; do not close the HID if a kernel ioctl is stuck."""
        if self._thread is None:
            self._close_owned_transport()
            if self.state==KeepaliveState.NEW:self.state=KeepaliveState.STOPPED
            return
        self._stop.set();self._thread.join(timeout)
        if self._thread.is_alive():raise TimeoutError('HID worker did not stop; its handle is still in use')
        self._thread=None
