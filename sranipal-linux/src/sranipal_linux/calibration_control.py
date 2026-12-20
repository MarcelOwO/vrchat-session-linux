"""Handle and result management for the local calibration control bridge.

This internal control protocol is not yet the native SRanipal ABI. Results
are retained until the next accepted command, making polling repeatable after
a lost client reply. The service thread alone executes device operations.
"""
from contextlib import closing
from itertools import count
from pathlib import Path
from secrets import randbelow
import sqlite3
from threading import Lock
from .calibration import CalibrationState

class CalibrationHandleError(ValueError):
    """The requested handle does not identify the active session."""

class CalibrationNotInitializedError(RuntimeError):
    """The camera calibration worker has not been initialized."""

# A replacement session in the same service process must not accept the
# previous session's handles when clients reconnect to the same socket path.
_handle_ids = count(1)

def _reserve_service_handle(directory):
    """Commit the allocation before exposing a signed 32-bit handle to a client."""
    path = Path(directory) / 'calibration-handles.sqlite3'
    try:
        with closing(sqlite3.connect(path, timeout=.2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS allocation (id INTEGER PRIMARY KEY CHECK (id=1), last_handle INTEGER NOT NULL)')
            row = db.execute('SELECT last_handle FROM allocation WHERE id=1').fetchone()
            if row is None:
                # Separate a new runtime directory from the usual small legacy IDs.
                handle = 0x10000000 + randbelow(0x40000000)
                db.execute('INSERT INTO allocation VALUES (1, ?)', (handle,))
            else:
                if type(row[0]) is not int or not 0 < row[0] < 0x7fffffff:
                    raise RuntimeError('Invalid or exhausted calibration handle counter')
                handle = row[0] + 1
                db.execute('UPDATE allocation SET last_handle=? WHERE id=1', (handle,))
        return handle
    except sqlite3.Error as error:
        raise RuntimeError('Could not reserve a calibration handle') from error


class CalibrationControl:
    def __init__(self,dispatcher,*,handle_directory=None):
        self._handle_directory = handle_directory
        self.dispatcher=dispatcher;self._lock=Lock();self._handle=None
        self._initial_token = None
        self._unresolved_before_request = False
        self._retired=False;self._unresolved_calibration=False;self._result=None;self._next_request=1;self._current_request=None

    def _reserve_request(self):
        if self._next_request>0x7fffffff:raise RuntimeError('Calibration request IDs exhausted')
        return self._next_request

    def _accepted(self,request,*,may_change_state=True):
        if may_change_state:
            self._unresolved_before_request = self._unresolved_calibration
            self._unresolved_calibration = True
        self._next_request+=1;self._current_request=request;self._result=None
        return request

    def initial(self, *, token=None):
        with self._lock:
            if self._retired:raise CalibrationNotInitializedError('Calibration session has ended')
            if self._handle is not None:raise RuntimeError('Calibration handle already active')
            handle = (next(_handle_ids) if self._handle_directory is None else
                      _reserve_service_handle(self._handle_directory))
            if handle>0x7fffffff:raise RuntimeError('Calibration handles exhausted')
            self._initial_token = token
            self._handle=handle;self._unresolved_calibration=False;self._result=None;self._current_request=None
            return self._handle

    def lookup_initial(self, token):
        """Look up an allocation after a lost response without creating a session."""
        with self._lock:
            if self._retired or token is None or self._initial_token != token:
                return None
            return self._handle

    def retire_on_disconnect(self):
        """Retire this session and flag a still-owned, potentially changed device state."""
        with self._lock:
            self._retired = True
            # Stop dispatch before classifying work. close() distinguishes a
            # queued request from one whose device write may have started.
            self.dispatcher.close()
            self._read_dispatcher_result()
            return self._handle is not None and self._unresolved_calibration

    def _validate(self,handle):
        if self._retired or self._handle is None:raise CalibrationNotInitializedError('Calibration is not initialized')
        if type(handle) is not int or handle!=self._handle:
            raise CalibrationHandleError('Invalid calibration handle')

    def send(self,handle,command,payload=None):
        with self._lock:
            self._validate(handle)
            request=self._reserve_request()
            self.dispatcher.submit(command,payload)
            return self._accepted(request)

    def result(self,handle,*,consume=False):
        return self.result_entry(handle,consume=consume)[1]

    def _read_dispatcher_result(self):
        result = self.dispatcher.take_result()
        if result is None:
            return
        self._result = result
        # A successful raw stop can still have an unverified or failed
        # profile restore. Only the completed HTC result settles the session.
        if result.command in (14, 15):
            return
        if result.outcome == 'reconciled':
            self._unresolved_calibration = result.reconciled_active is not False
        elif result.outcome == 'uncertain':
            self._unresolved_calibration = True
        elif result.stop_reported_inactive:
            self._unresolved_calibration = False
        elif result.command == 12 and result.device_status == 0:
            # Stopping can start a second device transaction to restore the profile.
            self._unresolved_calibration = result.outcome != 'acknowledged' or result.htc_error != 0
        elif result.command == 8 and result.outcome == 'acknowledged' and result.device_status == 0:
            self._unresolved_calibration = True
        else:
            # Rejection, cancellation and completed non-transition operations
            # leave any earlier ownership or uncertainty intact.
            self._unresolved_calibration = self._unresolved_before_request

    def result_entry(self,handle,*,consume=False):
        with self._lock:
            self._validate(handle)
            self._read_dispatcher_result()
            result=self._result
            if consume:self._result=None
            return (self._current_request if result is not None else None),result

    def reconcile(self,handle,device_calibration_active):
        """Queue an explicit operator attestation through the owner thread."""
        with self._lock:
            self._validate(handle)
            request=self._reserve_request()
            self.dispatcher.submit_reconciliation(device_calibration_active)
            return self._accepted(request)

    def query_tracker_state(self,handle):
        with self._lock:
            self._validate(handle)
            request=self._reserve_request()
            self.dispatcher.submit_tracker_state_query()
            return self._accepted(request,may_change_state=False)

    def save_local(self, handle):
        with self._lock:
            self._validate(handle)
            request = self._reserve_request()
            self.dispatcher.submit_save_local()
            return self._accepted(request, may_change_state=False)

    def restore_local(self, handle):
        with self._lock:
            self._validate(handle)
            request = self._reserve_request()
            self.dispatcher.submit_restore_local()
            return self._accepted(request)

    def release(self,handle,*,after_inactive_stop=None):
        with self._lock:
            self._validate(handle)
            if self.dispatcher.busy:raise RuntimeError('Calibration command is pending')
            if self.dispatcher.session.calibration.state!=CalibrationState.IDLE:
                raise RuntimeError('Calibration must be stopped or reconciled before release')
            if after_inactive_stop is not None:
                self._read_dispatcher_result()
                if (self._current_request != after_inactive_stop or self._result is None
                        or not self._result.stop_reported_inactive):
                    raise RuntimeError('No matching Stop result confirming inactive calibration')
            # Retire an unread completed result before permitting a new handle.
            self._initial_token = None
            self.dispatcher.take_result();self._result=None;self._handle=None;self._current_request=None
