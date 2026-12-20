"""Explicit experimental eye-session lifecycle and output pump.

No device is opened or commanded on construction. Caller selects the clock
method. Image association defaults to the recovered HTC buffer behavior.
"""
from enum import Enum
import math
import time
from .eye_runtime import DEFAULT_ASSOCIATION,EyeRuntime
from .eye_timesync_server import TimeSyncRequests
from .eye_clock import create_eye_clock
from .eye_session import SessionState
from .tobii_status import PROTOCOL_UNAUTHORIZED
from .frames import frame_directory, publish
from .usb_transport import LegacyClockNotSubmitted, UsbDeadlineExpired

class EyeServiceState(str,Enum):
    NEW='new'
    STARTING='starting'
    STREAMING='streaming'
    STOPPING='stopping'
    CLOSED='closed'
    FAILED='failed'

class EyeService:
    def __init__(self,session,*,clock_method,association=DEFAULT_ASSOCIATION,sync_interval,pipeline=None,
                 publisher=publish,clock=time.monotonic,clock_ns=time.monotonic_ns,
                 gaze_smoother=None,gaze_clock=None,publish_eye_image=False,max_image_age=None,max_match_age=None,
                 max_measurement_age=None,max_clock_age=None,clock_policy=None):
        if clock_method not in ('ctrl1','legacy'):raise ValueError('Select an explicit clock method')
        if isinstance(sync_interval,bool) or not isinstance(sync_interval,(int,float)) or not math.isfinite(sync_interval) or sync_interval<=0:
            raise ValueError('Select a positive finite sync interval')
        if not callable(clock) or not callable(clock_ns):raise TypeError('Expected monotonic clock functions')
        if max_clock_age is not None and (isinstance(max_clock_age,bool) or not isinstance(max_clock_age,(int,float))
                                          or not math.isfinite(max_clock_age) or max_clock_age<=0):
            raise ValueError('Maximum clock sample age must be finite and positive')
        self.clock_policy = clock_policy if clock_policy is not None else create_eye_clock()
        self.clock_backend = self.clock_policy.backend
        transport = getattr(getattr(session, 'link', None), 'transport', None)
        self.native_usb_clock_sample = (self.clock_backend == 'rust' and clock_ns is time.monotonic_ns
                                        and callable(getattr(transport, 'read_tracker_clock_sample', None))
                                        and callable(getattr(session, 'synchronize_usb_clock', None)))
        self.max_clock_age = max_clock_age
        self.streaming_wearable_events = 0
        self.streaming_image_events = 0
        self.unsynchronized_measurements = 0
        self.clock_age_dropped_measurements = 0
        self.event_capture = None
        self.record_clock_offsets = False
        self.session=session
        self.usb_device_info = None
        self.runtime=EyeRuntime(session,association=association,pipeline=pipeline,publisher=publisher,
                                gaze_smoother=gaze_smoother,gaze_clock=gaze_clock,publish_eye_image=publish_eye_image,
                                max_image_age=max_image_age,max_match_age=max_match_age,
                                max_measurement_age=max_measurement_age,arrival_clock=clock)
        image_age=max_image_age if max_image_age is not None else max_match_age
        if image_age is not None and hasattr(session,'limited_images'):
            session.limited_images.configure_freshness(image_age,clock=clock)
        self.clock_method=clock_method;self.sync_interval=float(sync_interval)
        self.clock=clock;self.clock_ns=clock_ns;self.next_sync=None
        self.parameter_server=None
        self.timesync_server=None
        self.timesync_requests=TimeSyncRequests()
        self.device_control_server=None
        self._stream_poll_due = False
        self.timesync_attempt_limit=1;self._timesync_pending=None
        self.calibration_workflow=None
        self.calibration_maintenance=None
        self.calibration_dispatcher=None
        self.calibration_server=None
        self.calibration_control=None
        self.diagnostics_server=None
        self.state=EyeServiceState.NEW;self.last_error=None;self.rejected_sync_samples=0

    def _fail(self,error):
        self.last_error=error;self.state=EyeServiceState.FAILED
        try:self._close_device_control_server()
        except Exception:pass
        try:self._close_calibration_server()
        except Exception:pass
        if self.calibration_dispatcher is not None:self.calibration_dispatcher.close()
        try:self._close_parameter_server()
        except Exception:pass
        try:self._close_timesync_server()
        except Exception:pass
        try:self.runtime.close()
        except Exception:pass
        self._advance_calibration()

    def begin_calibration(self):
        """Create a workflow and issue its start request on the service thread.

        The caller presents targets and invokes workflow operations between
        service steps; step routes responses and advances the workflow.
        """
        from .calibration_workflow import CalibrationWorkflow,WorkflowState
        if self.state!=EyeServiceState.STREAMING:raise RuntimeError('Eye service is not streaming')
        if self.calibration_dispatcher is not None:raise RuntimeError('Calibration dispatcher owns the calibration session')
        maintenance=self.calibration_maintenance
        if maintenance is not None and (maintenance.pending is not None or maintenance.uncertain):
            raise RuntimeError('Calibration maintenance is pending or uncertain')
        previous=self.calibration_workflow
        if previous is not None and previous.state == WorkflowState.NEW:
            # An acknowledged start rejection restores the existing workflow
            # to NEW. Keep its ownership and retry only on this explicit call.
            previous.start()
            return previous
        if previous is not None and previous.state not in (WorkflowState.COMPLETE,WorkflowState.CANCELLED):
            raise RuntimeError('A calibration workflow is already active or uncertain')
        workflow=CalibrationWorkflow(self.session)
        workflow.start()
        self.calibration_workflow=workflow
        return workflow

    def reconcile_console_calibration(self, *, device_calibration_active):
        """Recover the console workflow from an operator-attested device state."""
        from .calibration import CalibrationState
        from .calibration_workflow import CalibrationWorkflow, WorkflowState
        if self.state != EyeServiceState.STREAMING or self.calibration_dispatcher is not None:
            raise RuntimeError('Console reconciliation requires a streaming session owned by the console')
        if type(device_calibration_active) is not bool:
            raise ValueError('Supply the confirmed calibration state')
        calibration = self.session.calibration
        if self.session.tracker_state_pending or self.session.device_property_pending or calibration.pending:
            raise RuntimeError('Wait for the outstanding device request')
        self._advance_calibration()
        workflow = self.calibration_workflow
        maintenance = self.calibration_maintenance
        observed = CalibrationState.ACTIVE if device_calibration_active else CalibrationState.IDLE
        if calibration.state != CalibrationState.UNCERTAIN:
            lost_result = ((workflow is not None and workflow.state == WorkflowState.UNCERTAIN)
                           or (maintenance is not None and maintenance.uncertain))
            if not lost_result or calibration.state != observed:
                raise RuntimeError('No matching uncertain calibration to reconcile')
        calibration.reconcile(device_calibration_active=device_calibration_active)
        self.calibration_maintenance = None
        self.calibration_workflow = None
        if device_calibration_active:
            workflow = CalibrationWorkflow(self.session)
            workflow.state = WorkflowState.COLLECTING
            workflow.point_inventory_known = False
            self.calibration_workflow = workflow
        return self.calibration_workflow

    def _advance_calibration(self):
        if self.calibration_workflow is not None:self.calibration_workflow.advance()
        if self.calibration_maintenance is not None:self.calibration_maintenance.advance()
        if self.calibration_dispatcher is not None:self.calibration_dispatcher.advance()

    def enable_calibration_dispatcher(self):
        """Enable the client mailbox; commands run only on the service thread."""
        if self.state!=EyeServiceState.STREAMING:raise RuntimeError('Eye service is not streaming')
        if self.calibration_dispatcher is not None:raise RuntimeError('Calibration dispatcher already enabled')
        if self.calibration_workflow is not None or self.calibration_maintenance is not None:
            raise RuntimeError('Calibration is already owned by a workflow or maintenance client')
        from .calibration_dispatcher import CalibrationDispatcher
        self.calibration_dispatcher=CalibrationDispatcher(self.session)
        return self.calibration_dispatcher

    def maintenance(self):
        """Return explicit archive operations, available once streaming."""
        if self.state!=EyeServiceState.STREAMING:raise RuntimeError('Eye service is not streaming')
        if self.calibration_dispatcher is not None:raise RuntimeError('Calibration dispatcher owns the calibration session')
        self._guard_calibration_maintenance()
        if self.calibration_maintenance is None:
            from .calibration_maintenance import CalibrationMaintenance
            self.calibration_maintenance=CalibrationMaintenance(self.session,access_guard=self._guard_calibration_maintenance)
        return self.calibration_maintenance

    def _guard_calibration_maintenance(self):
        from .calibration_workflow import WorkflowState
        if self.state!=EyeServiceState.STREAMING:raise RuntimeError('Eye service is not streaming')
        if self.calibration_dispatcher is not None:raise RuntimeError('Calibration dispatcher owns the calibration session')
        workflow=self.calibration_workflow
        if workflow is not None and workflow.state not in (WorkflowState.NEW,WorkflowState.COMPLETE,WorkflowState.CANCELLED):
            raise RuntimeError('A calibration workflow is active or uncertain')

    def enable_calibration_control(self,*,restore_profile=None,no_local_profile=False,handle_directory=None):
        if type(no_local_profile) is not bool or (no_local_profile and restore_profile is not None):
            raise ValueError('Choose either no local profile or a restore profile')
        from .calibration_control import CalibrationControl
        dispatcher=self.enable_calibration_dispatcher()
        try:
            if restore_profile is not None:dispatcher.set_stop_restore_profile(restore_profile)
            if no_local_profile:dispatcher.set_no_local_profile()
            elif getattr(self.session, 'track_local_calibration', False):
                from .local_calibration_profile import LocalCalibrationProfile
                if isinstance(restore_profile, LocalCalibrationProfile):
                    dispatcher.track_profile_changes(restore_profile)
            self.calibration_control=CalibrationControl(dispatcher,handle_directory=handle_directory)
        except BaseException:
            dispatcher.close_if_idle();self.calibration_dispatcher=None
            raise
        return self.calibration_control

    def enable_calibration_api(self,*,directory=None,restore_profile=None,no_local_profile=False):
        """Share calibration handle ownership with the optional local socket."""
        from .calibration_server import CalibrationServer
        if self.calibration_server is not None:raise RuntimeError('Calibration API already enabled')
        if restore_profile is None and not no_local_profile:
            from .local_calibration_profile import LocalCalibrationProfile
            serial = (self.session.unit_info or {}).get('serial')
            if serial:
                restore_profile = LocalCalibrationProfile.for_device(serial)
        control=self.enable_calibration_control(restore_profile=restore_profile,no_local_profile=no_local_profile,
                                                handle_directory=frame_directory() if directory is None else directory)
        try:
            self.calibration_server=CalibrationServer(control,directory=directory).start()
        except BaseException:
            self.calibration_dispatcher.close_if_idle();self.calibration_dispatcher=None
            self.calibration_control=None
            raise
        return self.calibration_server

    def _close_calibration_server(self):
        server=self.calibration_server;self.calibration_server=None
        if server is not None:server.close()

    def enable_parameter_api(self,*,directory=None):
        """Explicitly start the same-user native eye-parameter control server."""
        if self.state in (EyeServiceState.CLOSED,EyeServiceState.FAILED):raise RuntimeError('Eye service is no longer active')
        if self.parameter_server is not None:raise RuntimeError('Parameter API is already enabled')
        from .eye_parameter_server import EyeParameterServer
        server=EyeParameterServer(self.runtime,directory=directory).start()
        self.parameter_server=server
        return server

    def _close_parameter_server(self):
        server=self.parameter_server;self.parameter_server=None
        if server is not None:server.close()

    def enable_timesync_api(self,*,directory=None,attempt_limit=1):
        """Allow same-user clients to request a service-thread clock sample."""
        if self.state in (EyeServiceState.CLOSED,EyeServiceState.FAILED):raise RuntimeError('Eye service is no longer active')
        if self.timesync_server is not None:raise RuntimeError('Time-sync API already enabled')
        if type(attempt_limit) is not int or not 1<=attempt_limit<=999:raise ValueError('Expected 1 to 999 time-sync attempts')
        from .eye_timesync_server import EyeTimeSyncServer
        server=EyeTimeSyncServer(self.timesync_requests,directory=directory).start();self.timesync_server=server
        self.timesync_attempt_limit=attempt_limit
        return server

    def enable_device_control_api(self,*,directory=None):
        if self.state in (EyeServiceState.CLOSED,EyeServiceState.FAILED):raise RuntimeError('Eye service is no longer active')
        if self.device_control_server is not None:raise RuntimeError('Device-control API already enabled')
        from .eye_device_control import EyeDeviceControlServer
        self.device_control_server=EyeDeviceControlServer(self.session,directory=directory).start()
        return self.device_control_server

    def _close_device_control_server(self):
        server=self.device_control_server;self.device_control_server=None
        if server is not None:server.close()

    def _close_timesync_server(self):
        self.timesync_requests.close()
        server=self.timesync_server;self.timesync_server=None
        self._timesync_pending=None
        if server is not None:server.close()

    def enable_diagnostics(self,*,directory=None):
        """Expose read-only snapshots to local clients of the same user."""
        if self.state in (EyeServiceState.CLOSED,EyeServiceState.FAILED):raise RuntimeError('Eye service is no longer active')
        if self.diagnostics_server is not None:raise RuntimeError('Diagnostics already enabled')
        self.runtime.enable_prediction_diagnostics()
        from .eye_diagnostics import EyeDiagnosticsServer
        server=EyeDiagnosticsServer(directory=directory)
        server.update(self)
        server.start();self.diagnostics_server=server
        return server

    def _refresh_diagnostics(self):
        if self.diagnostics_server is not None:self.diagnostics_server.update(self)

    def start(self):
        """Begin the handshake; this sends the first USB request."""
        if self.state!=EyeServiceState.NEW:raise RuntimeError('Eye service already started')
        try:self.runtime.activate_output();self.session.start();self.state=EyeServiceState.STARTING
        except BaseException as error:self._fail(error);raise
        finally:self._refresh_diagnostics()

    def _sync_if_due(self,deadline):
        now = self.clock()
        requests = self.timesync_requests
        new_token = requests.take() if requests.requested.is_set() else None
        token = new_token if new_token is not None else (
            self._timesync_pending[0] if self._timesync_pending is not None else None)
        waiting = token is not None and requests.is_waiting(token)
        self._timesync_pending, due = self.clock_policy.begin(
            self.next_sync, self._timesync_pending, now, new_token, waiting)
        if not due:
            return
        previous_sample = getattr(self.session.time_sync, 'last_sample', None)
        try:
            if self.native_usb_clock_sample:
                accepted = self.session.synchronize_usb_clock(self.clock_method, deadline)
            else:
                method = getattr(self.session, 'synchronize_' + self.clock_method + '_clock')
                accepted = method(deadline, clock_ns=self.clock_ns)
        except UsbDeadlineExpired as error:
            if self.clock_method != 'ctrl1' and not isinstance(error, LegacyClockNotSubmitted):
                raise
            outcome = 'not-submitted'
        else:
            if accepted:
                outcome = 'accepted'
            else:
                self.rejected_sync_samples += 1
                # A completed slow exchange succeeds for the SDK while the estimator
                # retains its previous offset. A submitted timeout has no sample.
                latest = getattr(self.session.time_sync, 'last_sample', None)
                outcome = 'slow' if latest is not previous_sample else 'no-sample'
            now = self.clock()
        self.next_sync, self._timesync_pending, completion = self.clock_policy.finish(
            self.next_sync, self._timesync_pending, outcome, now,
            self.sync_interval, self.timesync_attempt_limit)
        if completion is not None:
            token, status = completion
            requests.complete(token, status == 0, exhausted=status == -1)

    def _measurement_clock_gate(self):
        estimator = self.session.time_sync
        if self.clock_backend == 'rust' and self.clock_ns is time.monotonic_ns:
            native_gate = getattr(estimator, 'wearable_clock_gate', None)
            if native_gate is not None:
                now_us = self.clock_ns() // 1000 if self.max_clock_age is not None else 0
                return native_gate(now_us, self.max_clock_age)
        has_offset = estimator.offset is not None
        selected = None
        now_us = 0
        if has_offset and self.max_clock_age is not None:
            selected = estimator.selected_sample
            if selected is not None:
                now_us = self.clock_ns() // 1000
        return self.clock_policy.gate(has_offset, selected.host_after if selected is not None else None,
                                      now_us, self.max_clock_age)

    def _record_event(self, event):
        if self.event_capture is not None:
            if self.record_clock_offsets:
                from .timed_eye_capture import write_event
                write_event(self.event_capture, event.message, self.session.time_sync.offset)
            else:
                self.event_capture.write(event.message.encode())

    def _admitted_events(self, events):
        for event in events:
            if event.message.opcode == 0x505:
                self.streaming_wearable_events += 1
                gate = self._measurement_clock_gate()
                if gate == 'unsynchronized':
                    self.unsynchronized_measurements += 1
                    continue
                if gate == 'stale':
                    self.clock_age_dropped_measurements += 1
                    continue
            elif event.message.opcode in (0x508, 0x50b):
                self.streaming_image_events += 1
            yield event
            self._record_event(event)

    def step(self,deadline):
        """Advance handshake or streaming once, returning any published frames.

        A timing sample is requested explicitly here on reaching streaming and
        at the configured interval. SDK frames require an accepted clock sample.
        Foveated callback records retain their independent source timestamp.
        """
        if self.state not in (EyeServiceState.STARTING,EyeServiceState.STREAMING,EyeServiceState.STOPPING):
            raise RuntimeError('Eye service is not active')
        try:
            now = self.clock()
            if now >= deadline:return ()
            if self.state==EyeServiceState.STREAMING and self.calibration_dispatcher is not None:
                self.calibration_dispatcher.advance()
            if self.state==EyeServiceState.STREAMING and self.device_control_server is not None:self.device_control_server.advance()
            streaming = self.state == EyeServiceState.STREAMING
            if streaming and not self._stream_poll_due:
                now = self.clock()
            action = self.clock_policy.pump_action(streaming, self._stream_poll_due, now, deadline)
            if action == 'wait':
                return ()
            if action == 'sync':
                self._sync_if_due(deadline)
                # A control read may spend the entire step budget. Give bulk
                # input a turn before the next requested or periodic sample.
                self._stream_poll_due = True
            if self.clock()>=deadline:return ()
            events=self.session.poll(deadline)
            self._stream_poll_due = False
            if self.state==EyeServiceState.STREAMING and self.device_control_server is not None:self.device_control_server.advance()
            self._advance_calibration()
            if self.session.state==SessionState.CLOSED:
                self._close_device_control_server()
                try:self._close_parameter_server();self._close_timesync_server()
                finally:self.runtime.close()
                self.state=EyeServiceState.CLOSED;return ()
            if self.state == EyeServiceState.STARTING:
                streaming = self.session.state == SessionState.STREAMING
                if getattr(self.session,'image_subscription_error',None) == PROTOCOL_UNAUTHORIZED and self.runtime.association != 'wearable-only':
                    self.runtime.use_wearable_measurements()
                    if self.event_capture is not None and self.record_clock_offsets:
                        # No image subscription succeeded and no tracking event was recorded.
                        from .timed_eye_capture import write_header
                        self.event_capture.seek(0)
                        write_header(self.event_capture,'wearable-only',allow_partial=self.session.allow_partial_measurements)
                startup_count = getattr(self.session, 'startup_event_count', 0 if streaming else len(events))
                if self.runtime.association == 'htc-buffer':
                    for event in events[:startup_count]:
                        if event.message.opcode in (0x508, 0x50b):
                            self.runtime.consume(event)
                            self._record_event(event)
                events = events[startup_count:]
                if streaming:
                    self.state = EyeServiceState.STREAMING
                    if self.clock() < deadline:
                        self._sync_if_due(deadline)
                        if self._timesync_pending is not None:
                            self._stream_poll_due = True
            if self.state!=EyeServiceState.STREAMING:return ()
            return self.runtime.consume_batch(self._admitted_events(events))
        except Exception as error:self._fail(error);raise
        finally:self._refresh_diagnostics()

    def stop(self):
        """Request the session's acknowledged, reverse-order unsubscribe."""
        if self.state!=EyeServiceState.STREAMING:raise RuntimeError('Eye service is not streaming')
        if self.device_control_server is not None and self.device_control_server.busy:raise RuntimeError('Device-control operation is pending')
        if self.calibration_dispatcher is not None:
            from .calibration import CalibrationState
            if self.session.calibration.state!=CalibrationState.IDLE:
                raise RuntimeError('Calibration must be stopped or reconciled before unsubscribing')
            self.calibration_dispatcher.close_if_idle()
        try:
            if self.device_control_server is not None:self.device_control_server.freeze()
        except BaseException:
            if self.calibration_dispatcher is not None:self.calibration_dispatcher.reopen_after_failed_shutdown()
            raise
        try:self.session.stop();self.state=EyeServiceState.STOPPING
        except BaseException as error:
            if self.session.state!=SessionState.STREAMING:self._fail(error)
            elif self.calibration_dispatcher is not None:
                self.calibration_dispatcher.reopen_after_failed_shutdown()
            if self.state==EyeServiceState.STREAMING and self.device_control_server is not None:self.device_control_server.reopen()
            raise
        self._close_device_control_server()
        self._close_calibration_server()
        self._refresh_diagnostics()

    def close(self):
        """Close immediately without promising acknowledged unsubscribe."""
        self._close_device_control_server()
        if self.state==EyeServiceState.CLOSED:
            self._close_timesync_server()
            if self.diagnostics_server is not None:self.diagnostics_server.close();self.diagnostics_server=None
            return
        self._close_calibration_server()
        if self.calibration_dispatcher is not None:self.calibration_dispatcher.close()
        try:
            try:self._close_parameter_server();self._close_timesync_server()
            finally:self.runtime.close()
        finally:
            self.state=EyeServiceState.CLOSED
            self._advance_calibration()
            self._refresh_diagnostics()
            if self.diagnostics_server is not None:self.diagnostics_server.close();self.diagnostics_server=None
    def __enter__(self):return self
    def __exit__(self,*_):self.close()
