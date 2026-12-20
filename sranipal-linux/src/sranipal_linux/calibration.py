"""Transport-independent calibration lifecycle for recovered device commands.

State management is our host implementation, not a claim of a full original
service translation. Device acknowledgments, not sends, advance state.
"""
from dataclasses import dataclass
from enum import Enum
import math
import time
from .control_backend import control_backend,use_control_backend
from .tobii_commands import calibration_start,calibration_stop,calibration_compute,calibration_point,calibration_apply,calibration_retrieve,calibration_clear,lens_configuration
from .calibration_results import decode_calibration_result
from .tobii_status import PROTOCOL_STATE_ERROR

class CalibrationError(RuntimeError):pass

class CalibrationResponseExpired(CalibrationError):
    """The device reply arrived after the calibration transaction deadline."""

class InvalidProfileRead(ValueError):
    """A correlated read completed without a usable calibration blob."""

class CalibrationState(str,Enum):
    IDLE='idle'
    ACTIVE='active'
    WAITING='waiting'
    UNCERTAIN='uncertain'
    DISCONNECTED='disconnected'

@dataclass(frozen=True)
class PendingCalibration:
    command: object
    operation: str
    previous_state: CalibrationState
    deadline: float

@dataclass(frozen=True)
class CalibrationReply:
    message_id: int
    opcode: int
    status: int
    payload: bytes=b''

    @property
    def stop_reported_inactive(self):
        return self.opcode == 1020 and self.status == PROTOCOL_STATE_ERROR and not self.payload

class CalibrationSession:
    def __init__(self,*,clock=time.monotonic,timeout=30.0,validate_command=None,backend=None,
                 _native_lifecycle=True):
        self.backend=control_backend(backend)
        if isinstance(timeout,bool) or not math.isfinite(timeout) or timeout<=0:
            raise ValueError('Timeout must be finite and positive')
        self.validate_command = validate_command
        self.clock=clock
        self.timeout=float(timeout)
        self._state=CalibrationState.IDLE
        self.pending=None
        self.last_reply=None
        self.last_result=None
        self._failed_read = None
        self._next_id=1
        self.generation=0
        self._native = None
        if self.backend == 'rust' and _native_lifecycle:
            from .rust_calibration import RustCalibrationTransaction
            self._native = RustCalibrationTransaction(self.timeout)

    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, state):
        # Existing callers can supply an observed state before issuing a request.
        if self._native is None:
            self._state = state
        elif state == self._state:
            return
        elif self.pending is not None:
            raise CalibrationError('Cannot override a pending transaction')
        elif state in (CalibrationState.IDLE, CalibrationState.ACTIVE):
            self.reconcile(device_calibration_active=state == CalibrationState.ACTIVE)
        elif state == CalibrationState.UNCERTAIN:
            self.transport_failed()
        elif state == CalibrationState.DISCONNECTED:
            self.disconnect()
        else:
            raise CalibrationError('Waiting requires a pending calibration transaction')

    def _read_native_state(self, command=None):
        snapshot = self._native.snapshot()
        self._state = CalibrationState(snapshot.state)
        self._next_id = snapshot.next_id
        self.generation = snapshot.generation
        if snapshot.pending is None:
            self.pending = None
        elif command is not None:
            item = snapshot.pending
            self.pending = PendingCalibration(command, item.operation, CalibrationState(item.previous_state),
                                              item.deadline)
        if not snapshot.has_last_reply:
            self.last_reply = self.last_result = None

    def _release_native(self):
        # EyeSession has retired its transport. Keep its outstanding operation's
        # outcome readable by the dispatcher after releasing the native handle.
        if self._native is not None:
            try:
                self._failed_read = self._native.failed_read()
            finally:
                self._native.close()
                self._native = None

    def _request(self,operation,builder,allowed,message_id=None):
        if self._native is not None:
            next_id = self._native.candidate(operation)
        else:
            if self.pending is not None or self.state not in allowed:
                raise CalibrationError(f'{operation} unavailable in state {self.state.value}')
            next_id = self._next_id
        identity=next_id if message_id is None else message_id
        with use_control_backend(self.backend):
            command=builder(identity)
        command.encode(backend=self.backend)  # All validation occurs before mutating session state.
        if self.validate_command is not None:
            self.validate_command(command)
        now = self.clock()
        if self._native is not None:
            self._native.begin(operation, command, automatic=message_id is None, now=now)
            self._read_native_state(command)
            return command
        deadline=now+self.timeout
        if message_id is None:self._next_id=identity%0xffffffff+1
        self._failed_read = None
        self.pending=PendingCalibration(command,operation,self.state,deadline)
        self.state=CalibrationState.WAITING
        return command

    def start(self,*,message_id=None):
        return self._request('start',calibration_start,{CalibrationState.IDLE},message_id)

    def stop(self,*,message_id=None):
        return self._request('stop',calibration_stop,{CalibrationState.ACTIVE},message_id)

    def collect(self,point,*,eyes=3,per_eye_results=False,message_id=None):
        point = tuple(point)
        if type(per_eye_results) is not bool:
            raise ValueError('Expected a Boolean per-eye result option')
        # The Windows single-eye 2D entry point uses opcode 1032 and
        # returns the device's own eye-selection result.
        request_result = per_eye_results or (len(point) == 2 and eyes != 3)
        return self._request('collect', lambda i: calibration_point(i, point, eyes=eyes,
                             per_eye_results=request_result), {CalibrationState.ACTIVE}, message_id)

    def discard(self,point,*,eyes=3,message_id=None):
        return self._request('discard',lambda i:calibration_point(i,point,eyes=eyes,discard=True),{CalibrationState.ACTIVE},message_id)

    def compute(self,*,per_eye_results=False,message_id=None):
        return self._request('compute',lambda i:calibration_compute(i,per_eye_results=per_eye_results),{CalibrationState.ACTIVE},message_id)

    def retrieve(self,*,message_id=None):
        return self._request('retrieve',calibration_retrieve,{CalibrationState.IDLE},message_id)

    def retrieve_changed_profile(self, *, message_id=None):
        return self._request('retrieve_changed_profile', calibration_retrieve,
                             {CalibrationState.IDLE, CalibrationState.ACTIVE}, message_id)

    def apply(self,blob,*,message_id=None):
        return self._request('apply',lambda i:calibration_apply(i,blob),{CalibrationState.IDLE},message_id)

    def clear(self,*,message_id=None):
        return self._request('clear',calibration_clear,{CalibrationState.ACTIVE},message_id)

    def set_lens_configuration(self,first,second,*,message_id=None):
        return self._request('set_lens_configuration',lambda i:lens_configuration(i,first,second),{CalibrationState.IDLE},message_id)

    def accept(self,reply):
        """Return success only for a matching, timely device acknowledgment."""
        if not isinstance(reply,CalibrationReply):raise TypeError('Expected CalibrationReply')
        if type(reply.status) is not int or not 0<=reply.status<=0xffffffff or not isinstance(reply.payload,bytes):
            raise ValueError('Invalid device status/payload')
        pending=self.pending
        if pending is None:raise CalibrationError('No calibration request is pending')
        if (reply.message_id,reply.opcode)!=(pending.command.message_id,pending.command.opcode):
            raise CalibrationError('Unrelated or stale calibration response')
        if self._native is not None:
            try:
                result = self._native.accept(reply, self.clock())
            except (CalibrationResponseExpired, InvalidProfileRead):
                self._read_native_state()
                raise
            self._read_native_state()
            self.last_reply = reply
            self.last_result = result
            return reply.status == 0
        if self.expire():raise CalibrationResponseExpired('Calibration response arrived after its deadline')
        try:
            result=decode_calibration_result(reply,backend=self.backend)
        except ValueError as error:
            if reply.opcode != 1100:
                raise
            detail = f'Unusable calibration profile response: {error}'
            self.transport_failed(detail)
            raise InvalidProfileRead(detail) from error
        success=reply.status==0
        if pending.operation == 'stop' and (success or reply.stop_reported_inactive):
            self.state = CalibrationState.IDLE
        elif pending.operation == 'start' and success:
            self.state = CalibrationState.ACTIVE
        else:
            self.state = pending.previous_state
        self.pending=None
        self.last_reply=reply
        self.last_result=result
        # A compute acknowledgment is not proof of calibration accuracy or even
        # sufficient valid points. Preserve result payload for its own decoder.
        return success

    def reply_for(self, message_id, opcode):
        """Return None only while this exact calibration request is pending."""
        expected = (message_id, opcode)
        if self._native is not None:
            if not self._native.reply_completed(message_id, opcode):
                return None
            # Preserve the public reply object and detect a caller replacing it.
            if self.last_reply is None or (self.last_reply.message_id, self.last_reply.opcode) != expected:
                raise CalibrationError('Calibration transaction ended without its matching response')
            return self.last_reply
        if self._failed_read is not None and expected == self._failed_read[:2]:
            raise CalibrationError(self._failed_read[2])
        if self.state == CalibrationState.WAITING and self.pending is not None:
            command = self.pending.command
            if (command.message_id, command.opcode) == expected:
                return None
        elif self.state in (CalibrationState.IDLE, CalibrationState.ACTIVE) and self.pending is None:
            reply = self.last_reply
            if reply is not None and (reply.message_id, reply.opcode) == expected:
                return reply
        raise CalibrationError('Calibration transaction ended without its matching response')

    def expire(self):
        if self._native is not None:
            if self.pending is None or not self._native.expire(self.clock()):
                return False
            self._read_native_state()
            return True
        if self.pending is not None and self.clock()>=self.pending.deadline:
            self.transport_failed('Calibration profile retrieval timed out')
            return True
        return False

    def transport_failed(self, read_error='Calibration profile retrieval ended without a matching response'):
        pending = self.pending
        if self._native is not None:
            self._native.transport_failed(read_error)
            self._read_native_state()
            return
        self.pending = None
        if pending is not None and pending.command.opcode == 1100:
            self._failed_read = (pending.command.message_id, pending.command.opcode, read_error)
            self.last_reply = self.last_result = None
            self.state = pending.previous_state
        else:
            self.state = CalibrationState.UNCERTAIN

    def disconnect(self):
        if self._native is not None:
            self._native.disconnect()
            self._read_native_state()
            return
        self._failed_read = None
        self.pending=None
        self.last_reply=None
        self.last_result=None
        self.state=CalibrationState.DISCONNECTED
        self.generation+=1

    def reconcile(self,*,device_calibration_active):
        """Use actual device state after timeout/reconnection, never a guess."""
        if type(device_calibration_active) is not bool:raise ValueError('Supply actual boolean device state')
        if self._native is not None:
            self._native.reconcile(device_calibration_active)
            self._read_native_state()
            return
        if self.pending is not None:raise CalibrationError('Cannot reconcile a pending transaction')
        self.state=CalibrationState.ACTIVE if device_calibration_active else CalibrationState.IDLE
