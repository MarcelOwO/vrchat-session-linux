"""Opt-in local device-property mailbox. Device I/O runs on the service owner."""
import argparse
import copy
import json
import os
from pathlib import Path
import secrets
import socket
import struct
import sys
import threading
from .eye_parameter_server import EyeParameterServer
from .frames import frame_directory

_SIZE=struct.Struct('<I')
_MAX=4096
_MAX_REPLY=128*1024  # Up to 4094 advertised pairs of uint32 values.
_READS=('tracker_properties','stream_types','stream_columns','output_frequency','output_frequencies','advanced_output_frequency','advanced_output_frequencies','enabled_eye','tracker_state')

def _receive(sock,size):
    data=bytearray()
    while len(data)<size:
        part=sock.recv(size-len(data))
        if not part:raise OSError('Device-control connection closed')
        data.extend(part)
    return bytes(data)

def _read(sock, limit=_MAX):
    size=_SIZE.unpack(_receive(sock,4))[0]
    if not 0<size<=limit:raise ValueError('Invalid device-control message size')
    value=json.loads(_receive(sock,size))
    if not isinstance(value,dict):raise ValueError('Expected control object')
    return value

def _write(sock,value):
    body=json.dumps(value,separators=(',',':'),allow_nan=False).encode()
    if len(body)>_MAX_REPLY:raise ValueError('Control response exceeds bound')
    sock.sendall(_SIZE.pack(len(body))+body)

class _Ready:
    def get_gaze_sensitivity(self):return 0.

class EyeDeviceControlServer(EyeParameterServer):
    """One queued/in-flight operation; retain 64 completed local results.

    This project-private interface is separate from the Windows SDK ABI.
    Lost submission replies never cause an automatic replay.
    """
    def __init__(self,session,*,directory=None):
        super().__init__(_Ready(),directory=directory)
        self.path=self.directory/'eye-device-control.sock';self.session=session
        self._lock=threading.RLock();self._accepting=True;self._closed=False;self._queued=None;self._inflight=None
        self._records={};self._instance=secrets.token_hex(8);self._next=0

    @property
    def busy(self):
        with self._lock:return self._queued is not None or self._inflight is not None

    def freeze(self):
        with self._lock:
            if self.busy:raise RuntimeError('Device-control operation is pending')
            self._accepting=False

    def reopen(self):
        with self._lock:
            if self._closed:raise RuntimeError('Device control is closed')
            self._accepting=True

    def submit(self,action,name,value=None):
        from .tobii_commands import output_frequency_set,enabled_eye_set
        if action=='query':
            if name == 'stream_columns':
                from .stream_catalog import validate_column_stream
                validate_column_stream(value)
            elif name not in _READS or value is not None:
                raise ValueError('Unsupported property query')
        elif action=='set':
            if name=='output_frequency':output_frequency_set(1,value)
            elif name=='advanced_output_frequency':
                from .advanced_frequency import frequency_hz
                frequency_hz(value)
            elif name=='enabled_eye':enabled_eye_set(1,value)
            else:raise ValueError('Unsupported property update')
        else:raise ValueError('Unsupported device-control action')
        with self._lock:
            if not self._accepting or self.busy:raise RuntimeError('Device control is busy or closed')
            self._next+=1;token=f'{self._instance}:{self._next}'
            self._records[token]={'request_id':token,'action':action,'property':name,'outcome':'queued'}
            if name == 'stream_columns':
                self._records[token]['stream_id'] = value
            self._queued=(token,action,name,value)
            while len(self._records)>64:del self._records[next(iter(self._records))]
            return copy.deepcopy(self._records[token])

    def result(self,token):
        with self._lock:
            if not isinstance(token,str) or token not in self._records:raise ValueError('Unknown device-control request')
            return copy.deepcopy(self._records[token])

    def advance(self):
        """Only call on the eye-service owner thread, before/after polling."""
        with self._lock:
            if self._inflight is not None:
                token,key,identity,opcode=self._inflight;record=self._records[token]
                if identity is None:return # Owner is outside the lock issuing the write.
                pending=self.session.tracker_state_pending if key=='tracker_state' else self.session.device_property_pending
                completion=self.session.tracker_state_completion if key=='tracker_state' else self.session.device_property_completions.get(key)
                if getattr(self.session.state,'value',None)!='streaming':record['outcome']='uncertain'
                elif pending==((identity,opcode) if key=='tracker_state' else (key,identity,opcode)):return
                elif completion!=(identity,opcode):record['outcome']='uncertain'
                elif key=='tracker_state':
                    if self.session.tracker_state_error is not None:record.update(outcome='failed',error=self.session.tracker_state_error)
                    elif self.session.tracker_state_result is None:record['outcome']='uncertain'
                    else:
                        from .tracker_state import tracker_runtime_record,observations_from_tracker_record
                        try:
                            raw=tracker_runtime_record(self.session.tracker_state_result)
                            named=observations_from_tracker_record(raw)
                            number,present=struct.unpack_from('<II',raw,40)
                            record.update(outcome='complete',value={'power_save_active':named.power_save_active,
                                'device_paused':named.device_paused,'calibration_active':named.calibration_active,
                                'field7':number if present else None})
                        except ValueError as error:record.update(outcome='failed',error=str(error))
                elif record['action']=='query':
                    if key in self.session.device_property_errors:
                        record.update(outcome='failed',error=self.session.device_property_errors[key])
                    elif key in self.session.device_properties:
                        record.update(outcome='complete',value=self.session.device_properties[key])
                    else:record['outcome']='uncertain'
                else:record.update(self.session.device_property_updates[record['property']])
                self._inflight=None
            if self._queued is None:return
            pending = getattr(getattr(self.session, 'calibration', None), 'pending', None)
            if pending is not None and pending.operation == 'retrieve_changed_profile':
                return  # The background profile read owns the shared request path.
            token,action,name,value=self._queued;self._queued=None;record=self._records[token]
            key=name if action=='query' else name+'_update'
            self._inflight=(token,key,None,None);record['outcome']='pending'
        # USB submission may block. Keep result reads, busy rejection and close
        # available, while the reserved in-flight slot prevents a second send.
        try:
            command=(self.session.query_tracker_state() if action=='query' and name=='tracker_state' else
                     self.session.query_device_property(name,value) if action=='query' else
                     self.session.set_output_frequency(value) if name=='output_frequency' else
                     self.session.set_advanced_output_frequency(value) if name=='advanced_output_frequency' else self.session.set_enabled_eye(value))
        except (ValueError,RuntimeError,OSError) as error:
            from .eye_session import EyeSessionError
            with self._lock:
                if self._accepting:
                    record.update(outcome='rejected' if isinstance(error,(ValueError,EyeSessionError)) else 'uncertain',error=type(error).__name__)
                self._inflight=None
            return
        except BaseException:
            with self._lock:record['outcome']='uncertain';self._inflight=None
            raise
        with self._lock:
            if not self._accepting:
                record['outcome']='uncertain';self._inflight=None
            else:self._inflight=(token,key,command.message_id,command.opcode)

    def _handle(self,client):
        client.settimeout(.5)
        _,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid!=os.getuid():return
        try:
            request=_read(client)
            if request.get('action')=='result' and set(request)=={'action','request_id'}:reply=self.result(request['request_id'])
            elif set(request) in ({'action','property'},{'action','property','value'}):
                reply=self.submit(request['action'],request['property'],request.get('value'))
            else:raise ValueError('Invalid request fields')
        except (ValueError,RuntimeError) as error:reply={'outcome':'rejected','error':str(error)}
        _write(client,reply)

    def close(self):
        with self._lock:
            self._accepting=False;self._closed=True
            if self._queued is not None:self._records[self._queued[0]]['outcome']='cancelled';self._queued=None
            if self._inflight is not None:self._records[self._inflight[0]]['outcome']='uncertain';self._inflight=None
        super().close()

def request_control(request,*,directory=None,timeout=.5):
    path=(Path(directory) if directory is not None else frame_directory())/'eye-device-control.sock'
    body=json.dumps(request,separators=(',',':'),allow_nan=False).encode()
    if len(body)>_MAX:raise ValueError('Control request exceeds bound')
    sent=False
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
            client.settimeout(timeout);client.connect(str(path))
            _,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if uid!=os.getuid():raise PermissionError('Device-control server belongs to a different user')
            sent=True;client.sendall(_SIZE.pack(len(body))+body);return _read(client, _MAX_REPLY)
    except (OSError,ValueError) as error:
        if sent and request.get('action')!='result':raise RuntimeError('Submission outcome unknown; inspect service before resubmitting') from error
        raise

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory')
    sub=parser.add_subparsers(dest='action',required=True)
    query = sub.add_parser('query')
    query.add_argument('property',choices=_READS)
    query.add_argument('stream_id', nargs='?', type=lambda number:int(number, 0),
                       help='Wire stream ID in decimal or hexadecimal for stream_columns')
    setter=sub.add_parser('set');setter.add_argument('property',choices=('output_frequency','advanced_output_frequency','enabled_eye'));setter.add_argument('value',type=float)
    sub.add_parser('result').add_argument('request_id')
    args=parser.parse_args(argv);message={'action':args.action}
    if args.action=='result':message['request_id']=args.request_id
    else:
        message['property']=args.property
        if args.action == 'query':
            if (args.property == 'stream_columns') != (args.stream_id is not None):
                parser.error('stream_columns needs a stream ID and other queries take no argument')
            if args.stream_id is not None:
                from .stream_catalog import validate_column_stream
                try:validate_column_stream(args.stream_id)
                except ValueError as error:parser.error(str(error))
                message['value'] = args.stream_id
        if args.action=='set':
            value=args.value
            if args.property in ('enabled_eye','advanced_output_frequency') and value.is_integer():value=int(value)
            message['value']=value
    try:
        result=request_control(message,directory=args.directory);print(json.dumps(result,allow_nan=False));return 0 if result.get('outcome')!='rejected' else 1
    except (OSError,ValueError,RuntimeError) as error:print(str(error),file=sys.stderr);return 1

if __name__=='__main__':raise SystemExit(main())
