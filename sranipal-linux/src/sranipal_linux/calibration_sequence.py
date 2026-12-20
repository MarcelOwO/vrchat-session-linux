"""Presenter-driven, acknowledgment-based calibration client sequence.

The caller supplies actual HTC-coordinate targets and a renderer. This module
does not assume that a flat display corresponds to a valid headset target.
"""
from enum import Enum
from .calibration_client import CalibrationOutcomeUncertain
from .tobii_commands import calibration_point_from_htc

class SequenceState(str,Enum):
    NEW='new'
    CONFIGURING_LENSES='configuring_lenses'
    LENSES_CONFIGURED='lenses_configured'
    STARTING='starting'
    TARGET_READY='target_ready'
    READY_TO_CLEAR='ready_to_clear'
    CLEARING='clearing'
    COLLECTING='collecting'
    READY_TO_COMPUTE='ready_to_compute'
    COMPUTING='computing'
    READY_TO_STOP='ready_to_stop'
    STOPPING='stopping'
    CANCELLING='cancelling'
    COMPLETE='complete'
    CANCELLED='cancelled'
    TARGET_REJECTED='target_rejected'
    TARGETS_INCOMPLETE='targets_incomplete'
    ACTIVE_COMMAND_REJECTED='active_command_rejected'
    FAILED='failed'
    PRESENTATION_FAILED='presentation_failed'
    UNCERTAIN='uncertain'

class CalibrationSequence:
    """Coordinate an existing handle with a presenter; never retry a write.

    The presenter has ``present(point, index, total)`` and ``clear()`` methods.
    It is responsible for accurately rendering those coordinates in the HMD.
    The caller initiates each collection, compute and stop, either following
    the presenter's animation or after operator confirmation.
    Device acknowledgments do not establish calibration accuracy.
    Request IDs detect replacement of a result by another local client. The
    caller should still exclusively own the handle while the sequence runs.
    """
    def __init__(self,client,handle,targets,presenter,*,clear_before_collect=False,advance_on_target_rejection=False):
        if type(handle) is not int or handle<=0:raise ValueError('Expected a positive calibration handle')
        if not callable(getattr(presenter,'present',None)) or not callable(getattr(presenter,'clear',None)):
            raise TypeError('Presenter must implement present and clear')
        targets=tuple(tuple(point) for point in targets)
        if not 1<=len(targets)<=64:raise ValueError('Supply 1 to 64 calibration targets')
        device_points = {calibration_point_from_htc(point) for point in targets}
        if len(device_points) != len(targets):
            raise ValueError('Calibration targets must be distinct')
        target_position = getattr(presenter, 'target_position', None)
        if target_position is not None:
            positions = {tuple(target_position(point)) for point in targets}
            if len(positions) != len(targets):
                raise ValueError('Mapped overlay targets must be distinct')
        self.client=client;self.handle=handle;self.targets=targets;self.presenter=presenter
        self.state=SequenceState.NEW;self.index=0;self.last_result=None;self.pending_request=None
        self.cancel_presentation_error=None
        self.result_presentation_error=None
        self.clear_before_collect=clear_before_collect
        self.advance_on_target_rejection = advance_on_target_rejection
        self.rejected_targets = []

    def _try_hide(self):
        try:
            self.presenter.clear()
        except Exception as error:
            return error
        return None

    def result_timed_out(self):
        """Retain the submitted request ID for inspection and expire only this client wait."""
        if self.pending_request is None:
            raise RuntimeError('No calibration command is pending')
        self.state = SequenceState.UNCERTAIN
        self.result_presentation_error = self._try_hide()

    def _send(self,command,state,payload=None):
        try:request=self.client.send(self.handle,command,payload)
        except CalibrationOutcomeUncertain:
            self.state=SequenceState.UNCERTAIN
            self.result_presentation_error=self._try_hide()
            raise
        if type(request) is not int or request<=0:
            self.state=SequenceState.UNCERTAIN
            self.result_presentation_error=self._try_hide()
            raise CalibrationOutcomeUncertain('Accepted command has no usable request ID')
        self.pending_request=request;self.state=state

    def configure_lenses(self, ipd_meters):
        if self.state != SequenceState.NEW:
            raise RuntimeError('Lens configuration requires a new sequence')
        self._send(7, SequenceState.CONFIGURING_LENSES, ipd_meters)

    def start(self):
        if self.state not in (SequenceState.NEW, SequenceState.LENSES_CONFIGURED):raise RuntimeError('Sequence has already started')
        self._send(8,SequenceState.STARTING)

    def _present_target(self):
        try:
            self.presenter.present(self.targets[self.index], self.index, len(self.targets))
        except BaseException:
            self.state = SequenceState.PRESENTATION_FAILED
            raise
        self.state = SequenceState.TARGET_READY

    def revisit_rejected_target(self):
        """Show the same target again. Collection requires a new confirmation."""
        if self.state != SequenceState.TARGET_REJECTED:
            raise RuntimeError('No acknowledged target rejection to revisit')
        self._present_target()

    def confirm_target(self):
        if self.state != SequenceState.TARGET_READY:
            raise RuntimeError('No target is ready for collection')
        confirm_visible = getattr(self.presenter, 'confirm_visible_target', None)
        if confirm_visible is not None:
            try:
                confirm_visible()
            except BaseException:
                self.state = SequenceState.PRESENTATION_FAILED
                raise
        self._send(10,SequenceState.COLLECTING,self.targets[self.index])

    def clear_before_collection(self):
        """Explicitly clear the active device dataset before collecting."""
        if self.state not in (SequenceState.READY_TO_CLEAR,SequenceState.TARGET_READY) or self.index!=0:
            raise RuntimeError('Clear is only available before the first target')
        try:self.presenter.clear()
        except BaseException:self.state=SequenceState.PRESENTATION_FAILED;raise
        try:self._send(9,SequenceState.CLEARING)
        except Exception:
            if self.state!=SequenceState.UNCERTAIN:self.state=SequenceState.FAILED
            raise

    def compute(self):
        if self.state!=SequenceState.READY_TO_COMPUTE:raise RuntimeError('Targets are not complete')
        self._send(11,SequenceState.COMPUTING)

    def stop(self):
        if self.state!=SequenceState.READY_TO_STOP:raise RuntimeError('Calibration is not ready to stop')
        self._send(12,SequenceState.STOPPING)

    def cancel(self):
        """Explicitly stop collection; this does not roll back prior writes.

        A failed presenter must not prevent an explicit device stop. The
        overlay might still be visible if hiding it fails.
        """
        if self.state not in (SequenceState.READY_TO_CLEAR,SequenceState.TARGET_READY,SequenceState.READY_TO_COMPUTE,SequenceState.READY_TO_STOP,SequenceState.PRESENTATION_FAILED,SequenceState.ACTIVE_COMMAND_REJECTED,SequenceState.TARGET_REJECTED,SequenceState.TARGETS_INCOMPLETE):
            raise RuntimeError('Cancellation requires an idle, active calibration')
        self.cancel_presentation_error=self._try_hide()
        try:self._send(12,SequenceState.CANCELLING)
        except Exception:
            if self.state!=SequenceState.UNCERTAIN:self.state=SequenceState.FAILED
            raise

    def _finish_target(self):
        try:
            completed = getattr(self.presenter, 'point_collected', None)
            if completed is not None:
                completed()
            self.index += 1
            if self.index < len(self.targets):
                self._present_target()
                return
            self.presenter.clear()
        except BaseException:
            self.state = SequenceState.PRESENTATION_FAILED
            raise
        self.state = SequenceState.TARGETS_INCOMPLETE if self.rejected_targets else SequenceState.READY_TO_COMPUTE

    def advance(self, *, present_targets=True):
        """Poll once. Acknowledged target rejections may advance the automatic profile."""
        if self.state not in (SequenceState.CONFIGURING_LENSES,SequenceState.STARTING,SequenceState.CLEARING,SequenceState.COLLECTING,SequenceState.COMPUTING,SequenceState.STOPPING,SequenceState.CANCELLING):
            raise RuntimeError('No calibration command is pending')
        read_result = getattr(self.client, 'inspect_result', self.client.result)
        result = read_result(self.handle)
        if result is None:return None
        self.last_result=result
        self.result_presentation_error=None
        if result.request_id!=self.pending_request:
            self.state=SequenceState.UNCERTAIN
            self.result_presentation_error=self._try_hide()
            return result
        self.pending_request=None
        if result.outcome!='acknowledged' or result.raw_status!=0 or result.htc_status!=0:
            known_rejection = (result.htc_status not in (None, 0) and
                (result.outcome == 'rejected' or
                 (result.outcome == 'acknowledged' and result.raw_status not in (None, 0))))
            if self.state in (SequenceState.CLEARING, SequenceState.COLLECTING, SequenceState.COMPUTING) and known_rejection:
                if self.state == SequenceState.COLLECTING and self.advance_on_target_rejection and present_targets:
                    self.rejected_targets.append((self.index, result))
                    self._finish_target()
                    return result
                self.state = (SequenceState.TARGET_REJECTED if self.state == SequenceState.COLLECTING
                              else SequenceState.ACTIVE_COMMAND_REJECTED)
            else:
                self.state=(SequenceState.UNCERTAIN if result.outcome=='uncertain' or
                            (result.outcome=='acknowledged' and result.htc_status is None) else SequenceState.FAILED)
            self.result_presentation_error=self._try_hide()
            return result
        if self.state == SequenceState.CONFIGURING_LENSES:
            self.state = SequenceState.LENSES_CONFIGURED
        elif self.state == SequenceState.STARTING and self.clear_before_collect:
            self.state = SequenceState.READY_TO_CLEAR
        elif self.state in (SequenceState.STARTING,SequenceState.CLEARING):
            if present_targets:
                self._present_target()
            else:
                self.state = SequenceState.TARGET_READY
        elif self.state==SequenceState.COLLECTING:
            if present_targets:
                self._finish_target()
            else:
                self.index += 1
                self.state = SequenceState.READY_TO_COMPUTE if self.index == len(self.targets) else SequenceState.TARGET_READY
        elif self.state==SequenceState.COMPUTING:self.state=SequenceState.READY_TO_STOP
        elif self.state==SequenceState.CANCELLING:self.state=SequenceState.CANCELLED
        else:self.state=SequenceState.COMPLETE
        return result
