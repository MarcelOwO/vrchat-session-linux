"""Explicit text controls for the experimental calibration workflow.

Target presentation and the coordinate system are supplied by the operator.
No device action is performed until an explicit command is accepted.
"""
import math
import os
import select
import shlex

class CalibrationConsole:
    def __init__(self,service,output):
        self.service=service;self.output=output;self.workflow=None;self._reported=None
        self._query=None
        self._buffer=b'';self._eof=False;self._uncertain_reported=False
        self._maintenance_reported=None;self._maintenance_uncertain_reported=False

    def poll_input(self,fd):
        """Read available complete lines without waiting for partial input."""
        if self._eof or not select.select([fd],[],[],0)[0]:return
        chunk=os.read(fd,4096)
        if not chunk:
            self._eof=True
            if self._buffer:self._print('Discarded incomplete calibration command at end of input')
            self._buffer=b'';return
        self._buffer+=chunk
        while b'\n' in self._buffer:
            line,self._buffer=self._buffer.split(b'\n',1)
            if len(line)>4096:self._print('Calibration command exceeds 4096 bytes');continue
            try:self.command(line.decode('utf-8'))
            except UnicodeDecodeError:self._print('Calibration command is not UTF-8')
        if len(self._buffer)>4096:
            # Close command input instead of interpreting a truncated command.
            self._buffer=b'';self._eof=True
            self._print('Calibration input disabled: command exceeds 4096 bytes')

    def _print(self,message):
        print(message,file=self.output,flush=True)

    def help(self):
        self._print('Calibration commands: start | point X Y [Z] eyes=1|2|3 | point-eyes X Y eyes=1|2|3 | discard X Y [Z] eyes=1|2|3 | compute | compute-apply | compute-eyes | stop | retrieve PATH | save-local | apply PATH | clear | ipd-openvr LIBRARY | convergence | query-state | reconcile active|inactive | status | help')
        self._print('Present each target externally; coordinates use the device source units. Commands can change calibration.')

    def command(self,line):
        try:
            words=shlex.split(line)
            if not words:return
            verb=words[0].lower();args=words[1:]
            if verb=='help' and not args:self.help();return
            if verb=='convergence' and not args:
                sample=self.service.runtime.latest_convergence
                if sample is None:self._print('Convergence: unavailable')
                else:self._print(f'Convergence: valid={sample.valid} value={sample.value} source_timestamp={sample.source_timestamp}')
                return
            if verb == 'query-state' and not args:
                command = self.service.session.query_tracker_state()
                self._query = (command.message_id, command.opcode)
                self._print('Tracker state requested')
                return
            if verb == 'reconcile' and args in (['active'], ['inactive']):
                self.workflow = self.service.reconcile_console_calibration(device_calibration_active=args == ['active'])
                self._uncertain_reported = self._maintenance_uncertain_reported = False
                self._print(f'Console reconciled to operator-confirmed {args[0]} calibration')
                return
            if verb=='status' and not args:
                self._print('Calibration: '+('not started' if self.workflow is None else self.workflow.state.value));return
            if verb=='start' and not args:
                self.workflow=self.service.begin_calibration();self._uncertain_reported=False
            elif verb=='save-local' and not args:
                self.service.maintenance().save_local()
            elif verb in ('retrieve','apply') and len(args)==1:
                getattr(self.service.maintenance(),verb)(args[0])
            elif verb=='ipd-openvr' and len(args)==1:
                maintenance=self.service.maintenance()
                from .openvr_ipd import query_openvr_ipd
                reading=query_openvr_ipd(args[0])
                maintenance.set_openvr_ipd(reading.value,system_available=reading.system_available,property_error=reading.property_error)
                self._print(f'OpenVR IPD selected: {reading.selected_meters():.6f} m')
            else:
                if self.workflow is None:raise RuntimeError('Start calibration first')
                if verb in ('point','point-eyes','discard'):
                    if not args or not args[-1].startswith('eyes='):raise ValueError('Specify eyes=1, eyes=2, or eyes=3')
                    eyes=int(args.pop()[5:]);point=tuple(float(value) for value in args)
                    if len(point) not in (2,3) or not all(math.isfinite(value) for value in point):
                        raise ValueError('Provide two or three finite target coordinates')
                    if verb == 'discard':
                        self.workflow.discard(point, eyes=eyes)
                    else:
                        self.workflow.collect(point, eyes=eyes, per_eye_results=verb == 'point-eyes')
                elif verb in ('compute','compute-eyes') and not args:
                    self.workflow.compute(per_eye_results=verb=='compute-eyes')
                elif verb=='compute-apply' and not args:self.workflow.compute_and_apply()
                elif verb=='clear' and not args:self.workflow.clear()
                elif verb=='stop' and not args:self.workflow.stop()
                else:raise ValueError('Unknown command or arguments; type help')
            self._print(f'Calibration request sent: {verb}; awaiting acknowledgment')
        except (ValueError,RuntimeError,OSError) as error:self._print(f'Calibration command failed: {error}')

    def report(self):
        if self._query is not None:
            session = self.service.session
            if session.tracker_state_pending != self._query:
                result = session.tracker_state_result
                if session.tracker_state_completion != self._query:
                    self._print('Tracker state query interrupted or replaced')
                elif session.tracker_state_error:
                    self._print(f'Tracker state query failed: {session.tracker_state_error}')
                else:
                    active = result.calibration_active if result is not None else None
                    self._print('Reported calibration state: ' + {True:'active', False:'inactive', None:'unknown'}[active])
                self._query = None
        maintenance=self.service.calibration_maintenance
        if maintenance is not None:
            update=maintenance.last_update
            if update is not None and update is not self._maintenance_reported:
                self._maintenance_reported=update
                if update.read_error:
                    self._print(f'Calibration {update.operation} failed: {update.read_error}')
                else:
                    self._print(f'Calibration {update.operation}: {"accepted" if update.accepted else "rejected"} (device status {update.device_status})')
                if update.htc_error is not None:self._print(f'SRanipal command error: {update.htc_error}')
                if update.storage_error:self._print(f'Archive storage failed: {update.storage_error}')
                elif update.accepted and update.archive_path:self._print(f'Archive: {update.archive_path}')
            if maintenance.uncertain and not self._maintenance_uncertain_reported:
                self._print('Calibration maintenance outcome is uncertain; device state requires reconciliation')
                self._maintenance_uncertain_reported=True
        if self.workflow is None:return
        update=self.workflow.last_update
        if update is not None and update is not self._reported:
            self._reported=update
            self._print(f'Calibration {update.operation}: {"accepted" if update.accepted else "rejected"} (device status {update.device_status})')
            if update.htc_error is not None:self._print(f'SRanipal command error: {update.htc_error}')
            if update.result is not None and update.result.per_eye_result is not None:
                self._print(f'Per-eye result (uninterpreted): {update.result.per_eye_result}')
                self._print(f'Platform result value (meaning unknown): {update.result.platform_per_eye_result}')
        state=self.workflow.state.value
        if state=='uncertain' and getattr(self,'_uncertain_reported',False) is False:
            self._print('Calibration outcome is uncertain; device state requires reconciliation')
            self._uncertain_reported=True
