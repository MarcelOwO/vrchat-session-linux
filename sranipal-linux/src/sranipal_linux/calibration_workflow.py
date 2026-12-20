"""Explicit, acknowledgment-driven user-calibration workflow.

Targets and timing are supplied by the caller; no calibration command is sent
at construction and no calibration-quality claim is inferred from success.
This host workflow is not a recovered copy of HTC's original calibration UI.
"""
from dataclasses import dataclass
from enum import Enum
from .calibration import CalibrationError, CalibrationState
from .tobii_commands import calibration_point_from_htc
from .calibration_status import CALIBRATION_RESPONSE_OPCODES,htc_error_from_calibration_response

class WorkflowState(str,Enum):
    NEW='new'
    STARTING='starting'
    COLLECTING='collecting'
    WAITING_POINT='waiting_point'
    WAITING_DISCARD='waiting_discard'
    WAITING_CLEAR='waiting_clear'
    WAITING_COMPUTE='waiting_compute'
    COMPUTED='computed'
    STOPPING='stopping'
    COMPLETE='complete'
    CANCELLED='cancelled'
    UNCERTAIN='uncertain'

@dataclass(frozen=True)
class CollectedPoint:
    coordinates: tuple
    eyes: int

@dataclass(frozen=True)
class WorkflowUpdate:
    operation: str
    accepted: bool
    device_status: int
    result: object
    htc_error: int | None = None

class CalibrationWorkflow:
    """Drive user-directed points via an already streaming EyeSession.

    The owner must continue polling the session and call ``advance`` after
    each poll. No timeout, failure, or rejected reply is retried implicitly.
    """
    def __init__(self,session):
        self.session=session;self.state=WorkflowState.NEW;self.points=[];self.discards=[]
        self.point_inventory_known=True
        self.compute_result=None;self.last_update=None;self._pending=None

    def _request(self,operation,allowed,waiting,*args,**kwargs):
        if self.state not in allowed or self._pending is not None:
            raise RuntimeError(f'{operation} unavailable in workflow state {self.state.value}')
        previous=self.state
        command=self.session.calibrate(operation,*args,**kwargs)
        self._pending=(operation,command.message_id,command.opcode,previous,args,kwargs)
        self.state=waiting
        return command

    def start(self):
        return self._request('start',{WorkflowState.NEW},WorkflowState.STARTING)

    def collect(self,point,*,eyes=3,per_eye_results=False):
        point=tuple(point)
        return self._request('collect',{WorkflowState.COLLECTING,WorkflowState.COMPUTED},
                             WorkflowState.WAITING_POINT,point,eyes=eyes,per_eye_results=per_eye_results)

    def collect_htc(self,point,*,eyes=3):
        """Collect a 3D target expressed in the Windows HTC SDK coordinates.

        Accepted-point history records the converted device-side coordinates.
        The caller still presents the target and controls collection timing.
        """
        return self.collect(calibration_point_from_htc(point),eyes=eyes)

    def clear(self):
        """Clear the active calibration dataset, subject to device acknowledgment."""
        return self._request('clear',{WorkflowState.COLLECTING,WorkflowState.COMPUTED},WorkflowState.WAITING_CLEAR)

    def discard(self,point,*,eyes=3):
        """Ask the device to discard a point; eye-selection effects are unknown."""
        point=tuple(point)
        return self._request('discard',{WorkflowState.COLLECTING,WorkflowState.COMPUTED},
                             WorkflowState.WAITING_DISCARD,point,eyes=eyes)

    def compute(self,*,per_eye_results=False):
        return self._request('compute',{WorkflowState.COLLECTING,WorkflowState.COMPUTED},
                             WorkflowState.WAITING_COMPUTE,per_eye_results=per_eye_results)

    def compute_and_apply(self):
        """Request the platform service's combined operation (opcode 1070).

        An acknowledged request does not verify device persistence or accuracy.
        """
        return self.compute(per_eye_results=False)

    def stop(self):
        """End after compute or stop collection; no rollback is assumed."""
        return self._request('stop',{WorkflowState.COLLECTING,WorkflowState.COMPUTED},WorkflowState.STOPPING)

    def advance(self):
        """Consume the corresponding session acknowledgment, if available."""
        calibration=self.session.calibration
        if (calibration.state in (CalibrationState.UNCERTAIN,CalibrationState.DISCONNECTED) and
            self.state not in (WorkflowState.COMPLETE,WorkflowState.CANCELLED)):
            self._pending=None;self.state=WorkflowState.UNCERTAIN;return None
        if self._pending is None:return None
        operation,identity,opcode,previous,args,kwargs=self._pending
        try:
            reply = calibration.reply_for(identity, opcode)
        except CalibrationError:
            self._pending=None;self.state=WorkflowState.UNCERTAIN;return None
        if reply is None:return None
        accepted=reply.status==0;result=calibration.last_result
        self._pending=None
        mapped=(htc_error_from_calibration_response(opcode,reply.status, calibration=calibration)
                if opcode in CALIBRATION_RESPONSE_OPCODES else None)
        self.last_update=WorkflowUpdate(operation,accepted,reply.status,result,mapped)
        if not accepted:
            self.state = WorkflowState.CANCELLED if reply.stop_reported_inactive else previous
            return self.last_update
        if operation=='start':self.state=WorkflowState.COLLECTING
        elif operation=='collect':
            self.points.append(CollectedPoint(args[0],kwargs['eyes']))
            self.compute_result=None;self.state=WorkflowState.COLLECTING
        elif operation=='clear':
            self.points.clear();self.discards.clear();self.point_inventory_known=True
            self.compute_result=None;self.state=WorkflowState.COLLECTING
        elif operation=='discard':
            self.discards.append(CollectedPoint(args[0],kwargs['eyes']))
            self.point_inventory_known=False;self.compute_result=None;self.state=WorkflowState.COLLECTING
        elif operation=='compute':self.compute_result=result;self.state=WorkflowState.COMPUTED
        elif operation=='stop':
            self.state=WorkflowState.COMPLETE if previous==WorkflowState.COMPUTED else WorkflowState.CANCELLED
        return self.last_update
