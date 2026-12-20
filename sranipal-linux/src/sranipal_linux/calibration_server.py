"""Opt-in, same-user Unix socket for the internal calibration control bridge."""
import os
import socket
import struct
from .eye_parameter_server import EyeParameterServer
from .calibration_control import CalibrationHandleError,CalibrationNotInitializedError

_REQUEST=struct.Struct('<8sIii3f')
_RESPONSE=struct.Struct('<iiIii')
_DETAIL_LENGTH = struct.Struct('<H')
_MAX_DETAIL = 1024
_MAGIC=b'SRCALIB1'
_UNKNOWN=-0x80000000
_OUTCOME={'acknowledged':1,'rejected':2,'uncertain':3,'cancelled':4,'reconciled':5,
          'state_active':6,'state_inactive':7,'state_unknown':8,'unchanged':9}

class _Ready:
    def get_gaze_sensitivity(self):return 0.

class CalibrationServer(EyeParameterServer):
    """Carry bounded control messages; never issue device I/O on this thread.

    Response fields are status, handle/request ID, raw status, HTC status,
    outcome. The second field is a handle for initialization and a monotonic
    request ID for accepted commands or their results.
    This project-private protocol is not the Windows ABI. Unknown raw or HTC
    results use 0xffffffff and INT32_MIN respectively. An acknowledged
    outcome always carries a device reply, so 0xffffffff is then a real raw
    status rather than the absent-status sentinel.
    """
    def __init__(self,control,*,directory=None):
        super().__init__(_Ready(),directory=directory)
        self.control=control;self.path=self.directory/'eye-calibration.sock'

    def _handle(self,client):
        client.settimeout(.5)
        _,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid!=os.getuid():return
        body=bytearray()
        while len(body)<_REQUEST.size:
            data=client.recv(_REQUEST.size-len(body))
            if not data:return
            body.extend(data)
        magic,operation,handle,command,x,y,z=_REQUEST.unpack(body)
        status=0;output_handle=0;raw=0xffffffff;htc=_UNKNOWN;outcome=0
        extra = b''
        try:
            if magic!=_MAGIC:raise ValueError('Invalid protocol magic')
            if operation==1:
                token = (handle,command) if handle or command else None
                output_handle = self.control.initial(token=token)
            elif operation==12:
                found = self.control.lookup_initial((handle,command))
                if found is None:status=13
                else:output_handle=found
            elif operation==2:self.control.release(handle)
            elif operation==13:self.control.release(handle, after_inactive_stop=command)
            elif operation==3:
                payload=x if command==7 else (x,y,z) if command==10 else None
                output_handle=self.control.send(handle,command,payload)
            elif operation in (4,5,11):
                request_id,result=self.control.result_entry(handle,consume=operation==5)
                if result is None:status=13
                else:
                    output_handle=request_id
                    raw=0xffffffff if result.device_status is None else result.device_status
                    htc=_UNKNOWN if result.htc_error is None else result.htc_error
                    outcome=_OUTCOME[result.outcome]
                    if operation == 11:
                        text = (result.detail or '')[:_MAX_DETAIL]
                        text = ''.join(c if c.isprintable() else ' ' for c in text)
                        detail = text.encode('utf-8')[:_MAX_DETAIL].decode('utf-8', 'ignore').encode('utf-8')
                        extra = _DETAIL_LENGTH.pack(len(detail)) + detail
            elif operation==6:
                if command not in (0,1):raise ValueError('Expected explicit calibration state')
                output_handle=self.control.reconcile(handle,bool(command))
            elif operation==7:output_handle=self.control.query_tracker_state(handle)
            elif operation==8:
                # An independent non-consuming diagnostic view; outcome is a
                # presence flag so every uint32 follow-up value is representable.
                request_id,result=self.control.result_entry(handle)
                if result is None:status=13
                else:
                    output_handle=request_id
                    if result.followup_status is not None:
                        raw=result.followup_status;outcome=1
            elif operation==9:output_handle=self.control.save_local(handle)
            elif operation==10:output_handle=self.control.restore_local(handle)
            else:raise ValueError('Invalid operation')
        except CalibrationHandleError:status=1025
        except CalibrationNotInitializedError:status=-2
        except ValueError:status=1
        except RuntimeError:status=1017
        client.sendall(_RESPONSE.pack(status,output_handle,raw,htc,outcome) + extra)
