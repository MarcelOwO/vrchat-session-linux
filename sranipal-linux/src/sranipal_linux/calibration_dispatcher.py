"""Thread-safe command mailbox for user-directed HTC calibration operations.

Only the eye service thread may call advance; submit and take_result may be
called from client threads. This is an internal transport building block, not
an implementation of the Windows handle ABI or its error-code mapping.
"""
from dataclasses import dataclass
from threading import Lock
from .calibration import CalibrationError, CalibrationState
from .control_protocol import UnsupportedControlProtocol
from .tobii_commands import calibration_point_from_htc,lens_vectors_from_ipd

@dataclass(frozen=True)
class CalibrationCommandResult:
    command: int
    device_status: int | None
    outcome: str
    detail: str | None = None
    htc_error: int | None = None
    followup_status: int | None = None
    reconciled_active: bool | None = None
    stop_reported_inactive: bool = False

class CalibrationDispatcher:
    """Serialize commands and correlate their device acknowledgments.

    One command or unread result occupies the mailbox. An exception during
    sending can mean the device received the request, so it is never retried.
    """
    def __init__(self,session):
        self.session=session;self._lock=Lock();self._queued=None;self._inflight=None
        self._result=None;self._closed=False
        self._snapshot=None
        self.changed_profile = None
        self._deferred_stop_reply = None
        self._stop_plan=None;self._stop_profile=None;self._no_local_profile=False;self._restoring=False

    def set_no_local_profile(self):
        """Explicitly select the source's no-local-profile stop policy."""
        with self._lock:
            if self._closed or self._queued is not None or self._inflight is not None:
                raise RuntimeError('Calibration mailbox is not idle')
            if self._stop_plan is not None or self._stop_profile is not None:
                raise RuntimeError('A restore profile or plan is already selected')
            self._no_local_profile=True

    def set_stop_restore_plan(self,plan):
        """Supply explicitly identified profile state for the next stop."""
        from .calibration_restore import CalibrationRestorePlan
        if not isinstance(plan,CalibrationRestorePlan):raise TypeError('Expected a restore plan')
        info=self.session.unit_info
        identity=info.get('serial') if isinstance(info,dict) else None
        plan.blob_for(identity, calibration=self.session.calibration)  # Validate identity before any stop request.
        with self._lock:
            if self._closed or self._queued is not None or self._inflight is not None:
                raise RuntimeError('Calibration mailbox is not idle')
            if self._no_local_profile:raise RuntimeError('No-local-profile policy already selected')
            self._stop_plan=plan

    def set_stop_restore_profile(self,profile):
        """Use an explicitly imported local profile for subsequent stops.

        Resolve the device ID after each stop acknowledgment, not when the
        profile was loaded. An absent ID or mismatched serial prevents apply.
        """
        from .windows_calibration_profile import WindowsCalibrationProfile
        from .calibration_results import CalibrationArchive
        from .local_calibration_profile import LocalCalibrationProfile
        if not isinstance(profile,(WindowsCalibrationProfile, CalibrationArchive, LocalCalibrationProfile)):
            raise TypeError('Expected a calibration profile')
        if isinstance(profile, CalibrationArchive) and profile.profile_id is None:
            raise ValueError('Calibration archive lacks an observed profile ID')
        info=self.session.unit_info
        if not isinstance(info,dict) or info.get('serial')!=profile.device_identity:
            raise ValueError('Calibration profile serial does not match device')
        with self._lock:
            if self._closed or self._queued is not None or self._inflight is not None:
                raise RuntimeError('Calibration mailbox is not idle')
            if self._no_local_profile:raise RuntimeError('No-local-profile policy already selected')
            self._stop_profile=profile

    def track_profile_changes(self, profile):
        from .calibration_maintenance import ChangedCalibrationProfile
        from .local_calibration_profile import LocalCalibrationProfile
        if not isinstance(profile, LocalCalibrationProfile) or profile.device_identity != self.session.unit_info['serial']:
            raise ValueError('Local calibration profile must belong to this tracker')
        self.changed_profile = ChangedCalibrationProfile(self.session, profile)

    def submit(self,command,payload=None):
        if type(command) is not int or command not in (7,8,9,10,11,12):
            raise ValueError('Unsupported HTC calibration command')
        if command==7:
            args=lens_vectors_from_ipd(payload);operation='set_lens_configuration'
        elif command==10:
            args=(calibration_point_from_htc(payload),);operation='collect'
        else:
            if payload is not None:raise ValueError('Command does not accept a payload')
            operation={8:'start',9:'clear',11:'compute',12:'stop'}[command];args=()
        with self._lock:
            if self._closed:raise RuntimeError('Calibration dispatcher is closed')
            if self._queued is not None or self._inflight is not None or self._result is not None:
                raise RuntimeError('Calibration mailbox is busy')
            self._queued=(command,operation,args)

    def submit_reconciliation(self,device_calibration_active):
        """Queue an operator-attested state, never a device-side request."""
        if type(device_calibration_active) is not bool:raise ValueError('Expected an explicit boolean state')
        with self._lock:
            if self._closed:raise RuntimeError('Calibration dispatcher is closed')
            if self._queued is not None or self._inflight is not None or self._result is not None:
                raise RuntimeError('Calibration mailbox is busy')
            if self.session.calibration.state!=CalibrationState.UNCERTAIN:
                raise RuntimeError('Reconciliation requires an uncertain calibration state')
            self._queued=(13,'reconcile',(device_calibration_active,))

    def submit_tracker_state_query(self):
        """Queue a diagnostic read; it never reconciles calibration."""
        self._queue_operation(14, 'tracker_state')

    def submit_save_local(self):
        self._queue_operation(15, 'save_local')

    def submit_restore_local(self):
        self._queue_operation(16, 'restore_local')

    def _queue_operation(self, command, operation):
        with self._lock:
            if self._closed:raise RuntimeError('Calibration dispatcher is closed')
            if self._queued is not None or self._inflight is not None or self._result is not None:
                raise RuntimeError('Calibration mailbox is busy')
            self._queued=(command,operation,())

    def take_result(self):
        with self._lock:
            result=self._result;self._result=None
            return result

    @property
    def busy(self):
        with self._lock:return self._queued is not None or self._inflight is not None

    def advance(self):
        """Advance on the session's owner thread, without automatic retries."""
        monitor = self.changed_profile
        if monitor is not None:
            with self._lock:
                if self._closed:
                    return
                # Finish any active user transaction before dispatching a read.
                # A queued command may wait for a changed profile to be saved,
                # particularly Stop, which can restore the most recent archive.
                available = self._inflight is None or self._deferred_stop_reply is not None
            monitor.advance(available=available)
            if monitor.maintenance.pending is not None:
                return
        with self._lock:
            if self._closed:return
            if self._inflight is not None:
                command,identity,opcode=self._inflight
                if identity is None:return  # The owner is still writing the request.
                if command==14:
                    expected=(identity,opcode)
                    if self.session.tracker_state_pending==expected:return
                    self._inflight=None
                    if self.session.tracker_state_completion!=expected:
                        self._result=CalibrationCommandResult(command,None,'uncertain',
                            'Tracker-state transaction was interrupted or replaced')
                        return
                    result=self.session.tracker_state_result
                    if self.session.tracker_state_error is not None:
                        self._result=CalibrationCommandResult(command,None,'rejected',self.session.tracker_state_error)
                    elif result is None:self._result=CalibrationCommandResult(command,None,'uncertain')
                    else:
                        outcome={True:'state_active',False:'state_inactive',None:'state_unknown'}[result.calibration_active]
                        self._result=CalibrationCommandResult(command,None,outcome)
                    return
                reply = self._deferred_stop_reply
                if reply is None:
                    try:
                        reply = self.session.calibration.reply_for(identity,opcode)
                    except CalibrationError as error:
                        self._inflight = None
                        if command == 15:
                            self._snapshot = None
                            self._result = CalibrationCommandResult(command, None, 'rejected', str(error))
                            return
                        self._result = CalibrationCommandResult(command, 0 if self._restoring else None, 'uncertain',
                            str(error))
                        self._restoring = False
                        self._stop_plan = None
                        return
                    if reply is None:
                        return
                    if command == 12 and not self._restoring and reply.status == 0 and monitor and monitor.has_new_profile:
                        # A 3220 notification can share the USB read containing
                        # the Stop ack. Save that profile before looking up which
                        # archive to restore. Its retrieve replaces last_reply.
                        self._deferred_stop_reply = reply
                        return
                self._deferred_stop_reply = None
                self._inflight=None
                from .calibration_status import htc_error_from_calibration_response,htc_error_from_stop_restore_response
                if command == 15:
                    snapshot = self._snapshot
                    self._snapshot = None
                    operation = 'store_snapshot'
                    self._inflight = (command, None, None)
                elif self._restoring:
                    self._restoring=False;self._stop_plan=None
                    mapped=htc_error_from_stop_restore_response(reply.status, calibration=self.session.calibration)
                    self._result=CalibrationCommandResult(command,0,'acknowledged',htc_error=mapped,
                                                          followup_status=reply.status)
                    return
                elif command==12 and reply.status==0 and self._no_local_profile:
                    self._result=CalibrationCommandResult(command,0,'acknowledged',
                        'Explicit no-local-profile policy',htc_error=0)
                    return
                elif command==12 and reply.status==0 and (self._stop_plan is not None or self._stop_profile is not None):
                    from .local_calibration_profile import LocalCalibrationProfile
                    info=self.session.unit_info
                    identity=info.get('serial') if isinstance(info,dict) else None
                    lookup_detail = None
                    try:
                        if monitor and self.session.device_calibration_profile_id and (
                                (monitor.error and monitor.lookup_error is None) or monitor.has_new_profile):
                            raise ValueError(monitor.error or 'Current tracker profile has not been saved')
                        if self._stop_profile is not None and self._stop_plan is None and identity!=self._stop_profile.device_identity:
                            raise ValueError('Calibration profile serial does not match device')
                        if self._stop_plan is not None:
                            plan = self._stop_plan
                        elif isinstance(self._stop_profile, LocalCalibrationProfile):
                            try:
                                archive = self._stop_profile.load(calibration=self.session.calibration)
                            except (OSError, ValueError, RecursionError) as error:
                                # The original Stop handler joins success when
                                # local profile lookup fails (VA 0x62813e).
                                # Restore decisions and actual device failures
                                # remain outside this lookup-only fallback.
                                archive = None
                                lookup_detail = f'Local calibration profile unavailable: {error}'
                            plan = archive.restore_plan(self.session) if archive is not None else None
                        else:
                            plan = self._stop_profile.restore_plan(self.session)
                        blob=plan.blob_for(identity, calibration=self.session.calibration) if plan is not None else None
                    except (ValueError, OSError) as error:
                        self._stop_plan=None
                        self._result=CalibrationCommandResult(command,0,'rejected',str(error))
                        return
                    if blob is None:
                        self._stop_plan=None
                        self._result=CalibrationCommandResult(command,0,'acknowledged',lookup_detail,htc_error=0)
                        return
                    operation='apply';args=(blob,);self._restoring=True
                    self._inflight=(command,None,None)
                else:
                    if command==12:self._stop_plan=None
                    mapped=(htc_error_from_calibration_response(opcode,reply.status, calibration=self.session.calibration)
                            if opcode in (1010,1020,1031,1060,1070,1470) else None)
                    self._result=CalibrationCommandResult(command,reply.status,'acknowledged',htc_error=mapped,
                                                          stop_reported_inactive=reply.stop_reported_inactive)
                    return
            else:
                if self._queued is None:return
                command,operation,args=self._queued;self._queued=None
                # Reserve the mailbox before releasing the lock. A device write
                # can block; client calls and close must not wait for that I/O.
                self._inflight=(command,None,None)
        try:
            if operation == 'store_snapshot':
                update = snapshot.advance()
                if monitor is not None:
                    monitor.saved_current(snapshot, update)
                if update is None:
                    result = CalibrationCommandResult(command, None, 'uncertain')
                else:
                    detail = update.read_error or update.storage_error
                    outcome = 'rejected' if detail else 'acknowledged'
                    result = CalibrationCommandResult(command, update.device_status, outcome, detail)
                with self._lock:
                    if not self._closed:
                        self._inflight = None
                        self._result = result
                return
            if operation=='reconcile':
                if self.session.calibration.state!=CalibrationState.UNCERTAIN:
                    raise RuntimeError('Calibration state changed before reconciliation')
                self.session.calibration.reconcile(device_calibration_active=args[0])
                with self._lock:
                    if not self._closed:
                        self._inflight=None
                        self._result=CalibrationCommandResult(command,None,'reconciled',
                            'Operator-attested device state; no device query was performed', reconciled_active=args[0])
                return
            if operation == 'restore_local':
                from .local_calibration_profile import LocalCalibrationProfile
                if (self.session.calibration.state != CalibrationState.IDLE
                        or getattr(self.session, 'device_calibration_active', None) is True):
                    raise RuntimeError('Local profile restore requires idle calibration')
                serial = self.session.unit_info['serial']
                profile = LocalCalibrationProfile.for_device(serial)
                plan = profile.restore_plan(self.session)
                if plan is None:
                    raise ValueError('No local calibration profile for this tracker')
                blob = plan.blob_for(serial, calibration=self.session.calibration)
                if blob is None:
                    with self._lock:
                        if not self._closed:
                            self._inflight = None
                            self._result = CalibrationCommandResult(command, None, 'unchanged')
                    return
                operation, args = 'apply', (blob,)
            if operation == 'save_local':
                from .calibration_maintenance import CalibrationMaintenance
                self._snapshot = CalibrationMaintenance(self.session)
                sent = self._snapshot.save_local()
            elif operation == 'tracker_state':
                sent = self.session.query_tracker_state()
            else:
                sent = self.session.calibrate(operation,*args)
        except Exception as error:
            state=self.session.calibration.state
            outcome='uncertain' if state in (CalibrationState.UNCERTAIN,CalibrationState.DISCONNECTED) else 'rejected'
            with self._lock:
                if not self._closed:
                    self._inflight=None
                    htc_error = None
                    if isinstance(error, UnsupportedControlProtocol) and command in (7, 10):
                        from .calibration_status import htc_error_from_stream_engine
                        # Platform status 2 goes through the generic conversion
                        # to Stream Engine status 3 on both HTC paths.
                        htc_error = htc_error_from_stream_engine(3, calibration=self.session.calibration)
                    self._result=CalibrationCommandResult(command,0 if self._restoring else None,outcome,str(error),
                                                          htc_error=htc_error)
                    if command == 15:
                        self._snapshot = None
                    elif command != 16:
                        self._restoring=False;self._stop_plan=None
            return
        with self._lock:
            if self._closed:return
            self._inflight=(command,sent.message_id,sent.opcode)

    def close(self):
        with self._lock:
            if self._closed:return
            self._closed=True
            if self._inflight is not None:
                self._result=CalibrationCommandResult(self._inflight[0],0 if self._restoring else None,'uncertain')
            elif self._queued is not None:
                self._result=CalibrationCommandResult(self._queued[0],None,'cancelled')
            self._queued=None;self._inflight=None

    def close_if_idle(self):
        """Atomically prevent further submissions, unless a command is active."""
        with self._lock:
            if self._queued is not None or self._inflight is not None:
                raise RuntimeError('Calibration command is queued or pending')
            self._closed=True

    def reopen_after_failed_shutdown(self):
        """Undo an idle shutdown gate if the service remains streaming."""
        with self._lock:
            if not self._closed or self._queued is not None or self._inflight is not None:
                raise RuntimeError('Cannot reopen calibration mailbox')
            self._closed=False
