"""Explicit client for the experimental same-user calibration control API.

Mutating commands are sent once. A lost reply is an uncertain outcome, never
an invitation to replay a calibration operation automatically.
"""
import argparse
from dataclasses import dataclass
import math
import os
from pathlib import Path
import shlex
import socket
import struct
import sys
from .calibration_server import _REQUEST,_RESPONSE,_MAGIC,_UNKNOWN,_DETAIL_LENGTH,_MAX_DETAIL
from .frames import frame_directory

class CalibrationClientError(RuntimeError):pass
class CalibrationOutcomeUncertain(CalibrationClientError):pass
class CalibrationReadUnavailable(CalibrationClientError):
    """Transport failed during a non-consuming query that can be repeated."""

class CalibrationRejected(CalibrationClientError):
    def __init__(self,status):self.status=status;super().__init__(f'Calibration request rejected (status {status})')

@dataclass(frozen=True)
class CalibrationResult:
    raw_status:int|None
    htc_status:int|None
    outcome:str
    request_id:int|None=None
    detail:str|None=None

@dataclass(frozen=True)
class CalibrationFollowup:
    request_id:int
    raw_status:int|None

def _receive(client, length):
    data = bytearray()
    while len(data) < length:
        chunk = client.recv(length - len(data))
        if not chunk:
            raise OSError('Calibration server closed the connection')
        data.extend(chunk)
    return data


class CalibrationClient:
    def __init__(self,*,directory=None,timeout=.5):
        if isinstance(timeout,bool) or not isinstance(timeout,(int,float)) or not math.isfinite(timeout) or timeout<=0:
            raise ValueError('Timeout must be positive and finite')
        self.path=(Path(directory) if directory is not None else frame_directory())/'eye-calibration.sock'
        self.timeout=float(timeout)

    def _request(self,operation,handle=0,command=0,values=(0.,0.,0.)):
        try:message=_REQUEST.pack(_MAGIC,operation,handle,command,*values)
        except (OverflowError,struct.error,TypeError) as error:raise ValueError('Invalid calibration request') from error
        detail = None
        sent=False
        try:
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(self.timeout);client.connect(str(self.path))
                _,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                if uid!=os.getuid():raise PermissionError('Calibration server belongs to a different user')
                # Once send begins, a partial request or lost response cannot be
                # distinguished from a successfully accepted operation.
                sent=True;client.sendall(message)
                status,returned,raw,htc,outcome = _RESPONSE.unpack(_receive(client, _RESPONSE.size))
                if operation == 11 and status == 0:
                    length, = _DETAIL_LENGTH.unpack(_receive(client, _DETAIL_LENGTH.size))
                    if length > _MAX_DETAIL:
                        raise CalibrationClientError('Calibration detail exceeds response limit')
                    try:
                        detail = _receive(client, length).decode('utf-8') or None
                    except UnicodeDecodeError as error:
                        raise CalibrationClientError('Invalid calibration detail encoding') from error
        except OSError as error:
            if sent and operation in (1,2,3,5,6,7,9,10,13):
                raise CalibrationOutcomeUncertain('Request may have been accepted; do not retry blindly') from error
            if operation in (4, 8, 11, 12) and not isinstance(error, PermissionError):
                raise CalibrationReadUnavailable(f'Calibration read unavailable: {error}') from error
            raise CalibrationClientError(f'Calibration connection failed: {error}') from error
        if status==13 and operation in (4,5,8,11,12):return None
        if status!=0:raise CalibrationRejected(status)
        if operation in (1,12):
            if operation == 1 and returned <= 0:
                raise CalibrationOutcomeUncertain('Initialization succeeded without a valid handle')
            if returned<=0:raise CalibrationClientError('Invalid calibration handle from server')
            return returned
        if operation in (3,6,7,9,10):
            if returned<=0:raise CalibrationOutcomeUncertain('Request accepted but server did not return a request ID')
            return returned
        if operation in (4,5,11):
            names={1:'acknowledged',2:'rejected',3:'uncertain',4:'cancelled',5:'reconciled',
                   6:'state_active',7:'state_inactive',8:'state_unknown',9:'unchanged'}
            if outcome not in names:raise CalibrationClientError('Invalid calibration outcome from server')
            if returned<=0:raise CalibrationClientError('Calibration result has no request ID')
            # Acknowledged outcomes always carry an actual device reply; all
            # uint32 statuses, including 0xffffffff, must survive the wire.
            # Non-acknowledged outcomes use that value as the absent sentinel.
            raw_status=raw if outcome==1 or raw!=0xffffffff else None
            return CalibrationResult(raw_status,None if htc==_UNKNOWN else htc,names[outcome],returned,detail)
        if operation==8:
            if returned<=0 or outcome not in (0,1):raise CalibrationClientError('Invalid calibration follow-up response')
            return CalibrationFollowup(returned,raw if outcome else None)
        return None

    def initial(self):
        # Legacy servers ignore these two fields for initialization.
        token = struct.unpack('<ii', os.urandom(8))
        while token == (0,0):
            token = struct.unpack('<ii', os.urandom(8))
        try:
            return self._request(1, *token)
        except CalibrationOutcomeUncertain as error:
            try:
                handle = self._request(12, *token)
            except CalibrationClientError as recovery_error:
                raise error from recovery_error
            if handle is None:
                raise error
            return handle

    def release(self,handle):return self._request(2,handle)
    def release_after_inactive_stop(self, handle, request):
        """Retire only the handle with this retained, device-confirmed Stop result."""
        if type(request) is not int or request <= 0:
            raise ValueError('Expected a positive Stop request ID')
        return self._request(13, handle, request)

    def send(self,handle,command,payload=None):
        if type(command) is not int or command not in (7,8,9,10,11,12):raise ValueError('Unsupported command')
        if command==7:values=(payload,0.,0.)
        elif command==10:
            try:values=tuple(payload)
            except TypeError as error:raise ValueError('Expected a 3D point') from error
            if len(values)!=3:raise ValueError('Expected a 3D point')
        elif payload is None:values=(0.,0.,0.)
        else:raise ValueError('Command does not accept a payload')
        if any(isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x) for x in values):
            raise ValueError('Calibration values must be finite numbers')
        return self._request(3,handle,command,values)
    def result(self,handle,*,consume=False):return self._request(5 if consume else 4,handle)
    def inspect_result(self, handle):
        """Read status and its explanation together, retaining the result."""
        try:
            return self._request(11, handle)
        except CalibrationRejected as error:
            if error.status != 1:
                raise
            return self.result(handle)  # Earlier server without detailed reads.

    def reconcile(self,handle,*,device_calibration_active):
        if type(device_calibration_active) is not bool:raise ValueError('Supply an explicit boolean device state')
        return self._request(6,handle,int(device_calibration_active))
    def query_tracker_state(self,handle):return self._request(7,handle)
    def save_local(self,handle):return self._request(9,handle)
    def restore_local(self,handle):return self._request(10,handle)
    def followup(self,handle):
        """Read the last result's optional restore status without consuming it.

        Compare its request ID with result() because another client could have
        replaced the result between the two socket calls.
        """
        return self._request(8,handle)

def main(argv=None):
    parser=argparse.ArgumentParser(description='Explicit manual client for the eye service calibration API')
    parser.add_argument('--directory',help='Service socket directory')
    parser.add_argument('--handle',type=int,help='Reconnect to a previously allocated handle')
    args=parser.parse_args(argv)
    try:
        client=CalibrationClient(directory=args.directory)
        if args.handle is not None and args.handle<=0:raise ValueError('Handle must be positive')
        handle=client.initial() if args.handle is None else args.handle
    except (ValueError,CalibrationClientError,RuntimeError) as error:
        print(f'Calibration connection failed: {error}',file=sys.stderr);return 1
    print(f'Calibration handle {handle}; present targets externally in HTC 3D coordinates.')
    print('Commands: start, point X Y Z, clear, compute, stop, ipd VALUE, status, query-state, save-local, restore-local, reconcile active|inactive, release, quit')
    print('Query results are experimental observations; only reconcile after independently verifying device state.')
    try:
        while True:
            try:words=shlex.split(input('calibration> '))
            except EOFError:print();break
            except ValueError as error:print(f'Invalid input: {error}');continue
            if not words:continue
            verb=words[0].lower();args=words[1:]
            try:
                if verb=='quit' and not args:break
                if verb=='release' and not args:client.release(handle);print('Handle released');return 0
                if verb=='status' and not args:
                    result=client.inspect_result(handle)
                    print('Pending or no result' if result is None else f'{result.outcome}: device={result.raw_status}, HTC={result.htc_status}')
                    if result is not None:
                        if result.detail:
                            print(result.detail)
                        followup=client.followup(handle)
                        if followup is None or followup.request_id!=result.request_id:
                            print('Result changed while reading follow-up status')
                        elif followup.raw_status is not None:
                            print(f'Restore device status: {followup.raw_status}')
                    continue
                if verb=='reconcile' and len(args)==1 and args[0] in ('active','inactive'):
                    client.reconcile(handle,device_calibration_active=args[0]=='active')
                    print('Reconciliation queued; use status to inspect its result')
                    continue
                if verb=='restore-local' and not args:
                    request = client.restore_local(handle)
                    print(f'Local profile restore queued (request {request}); use status to inspect its result')
                    continue
                if verb=='save-local' and not args:
                    request = client.save_local(handle)
                    print(f'Profile snapshot queued (request {request}); use status to check storage completion')
                    continue
                if verb=='query-state' and not args:
                    client.query_tracker_state(handle)
                    print('Diagnostic query queued; use status to inspect its result')
                    continue
                commands={'start':8,'clear':9,'compute':11,'stop':12}
                if verb in commands and not args:client.send(handle,commands[verb])
                elif verb=='point' and len(args)==3:client.send(handle,10,tuple(float(x) for x in args))
                elif verb=='ipd' and len(args)==1:client.send(handle,7,float(args[0]))
                else:print('Invalid command');continue
                print('Request sent; use status to inspect its result before another command')
            except (ValueError,CalibrationClientError) as error:print(f'Calibration error: {error}')
    except KeyboardInterrupt:print()
    print(f'Handle {handle} was not automatically released; reconcile the session before closing it.')
    return 1

if __name__=='__main__':raise SystemExit(main())
