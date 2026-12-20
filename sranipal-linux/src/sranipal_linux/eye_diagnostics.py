"""Read-only, same-user snapshots of the experimental eye service.

Snapshots contain observations, not assertions that tracking is accurate or
that a device supports a particular state. Null means no notification yet.
"""
from dataclasses import asdict
import argparse
import json
import os
from pathlib import Path
import socket
import struct
import sys
import threading
import time

from .eye_parameter_server import EyeParameterServer
from .frames import frame_directory
from .eye_device_info import PLATFORM_INFO_KEYS

_MAGIC=b'SRDIAG01'
_LENGTH=struct.Struct('<I')
_MAX_RESPONSE=16384

class _Ready:
    def get_gaze_sensitivity(self):return 0.0

class EyeDiagnosticsServer(EyeParameterServer):
    def __init__(self,*,directory=None):
        super().__init__(_Ready(),directory=directory)
        self.path=self.directory/'eye-diagnostics.sock'
        self._snapshot=b'{}'
        self._snapshot_lock=threading.Lock()

    def update(self,service):
        """Called by the service owner thread, never by the socket thread."""
        session=service.session;runtime=service.runtime
        prediction_backend = getattr(runtime, 'prediction_backend', None)
        tracker = runtime.pipeline if prediction_backend == 'rust' else getattr(runtime.pipeline, 'tracker', None)
        session_state=getattr(session,'state',None)
        selected = getattr(getattr(session,'time_sync',None),'selected_sample',None)
        latest = getattr(getattr(session,'time_sync',None),'last_sample',None)
        usb_info = getattr(service,'usb_device_info',None)
        transport = getattr(getattr(session, 'link', None), 'transport', None)
        worker = getattr(service, 'hid_keepalive', None)
        facial_input_status = getattr(service, 'facial_input_status', None)
        snapshot={
            'facial_input':facial_input_status() if callable(facial_input_status) else None,
            'hid_keepalive': worker.status_snapshot() if worker is not None else None,
            'schema':1,
            'module':'eye',
            'snapshot_monotonic_ns':time.monotonic_ns(),
            'service_state':service.state.value,
            'protocol_version':getattr(session, 'protocol_version', None),
            'ppu_state':asdict(session.ppu_state) if getattr(session, 'ppu_state', None) is not None else None,
            'ppu_authorized':getattr(session, 'ppu_authorized', False),
            'session_state':getattr(session_state,'value',None),
            'usb_device_info':({key:usb_info[key] for key in PLATFORM_INFO_KEYS if key in usb_info}
                               if usb_info is not None else None),
            'clock_method':service.clock_method,
            'clock_backend':service.clock_backend,
            'discovery_backend':getattr(service, 'discovery_backend', None),
            'native_usb_clock_sample':service.native_usb_clock_sample,
            'usb_input_queue':getattr(transport, 'input_queue_status', None),
            'clock_synchronized':getattr(getattr(session,'time_sync',None),'offset',None) is not None,
            'rejected_sync_samples':service.rejected_sync_samples,
            'clock_offset_us':getattr(getattr(session,'time_sync',None),'offset',None),
            'selected_sync_host_after_us':selected.host_after if selected is not None else None,
            'last_clock_reply_round_trip_us':latest.delay if latest is not None else None,
            'selected_sync_round_trip_us':selected.delay if selected is not None else None,
            'streaming_wearable_events':service.streaming_wearable_events,
            'streaming_image_events':service.streaming_image_events,
            'unsynchronized_measurements':service.unsynchronized_measurements,
            'clock_age_dropped_measurements':service.clock_age_dropped_measurements,
            'rejected_image_events':runtime.rejected_image_events,
            'last_image_decode_error':runtime.last_image_decode_error,
            'last_decoded_wearable_field_ids':getattr(session, 'last_decoded_wearable_field_ids', None),
            'rejected_wearable_samples':runtime.rejected_wearable_samples,
            'last_wearable_decode_error':runtime.last_wearable_decode_error,
            'frames_published':runtime.frames_published,
            'image_pipeline_frames':runtime.image_pipeline_frames,
            'mean_image_pipeline_ms':(runtime.image_pipeline_total_ns / runtime.image_pipeline_frames / 1e6
                                      if runtime.image_pipeline_frames else None),
            'last_image_pipeline_ms':(runtime.last_image_pipeline_ns / 1e6
                                      if runtime.last_image_pipeline_ns is not None else None),
            'prediction_diagnostics':(runtime.prediction_diagnostics.report()
                                      if runtime.prediction_diagnostics is not None else None),
            'prediction_backend':prediction_backend,
            'inference_cache':getattr(tracker, 'inference_cache_info', None),
            'numeric_backend':getattr(tracker, 'numeric_backend', None),
            'inference_backend':getattr(tracker, 'inference_backend', None),
            'gaze_numeric_backend':getattr(getattr(runtime, 'gaze_smoother', None), 'numeric_backend', None),
            'tracking_numeric_backend':getattr(session, 'tracking_numeric_backend', None),
            'wire_backend':getattr(getattr(session,'link',None),'wire_backend',None),
            'last_publication':runtime.last_publication,
            'image_publications':runtime.image_publications.copy(),
            'image_updates_by_eye':list(runtime.image_updates_by_eye),
            'last_image_update_monotonic_ns_by_eye':list(runtime.last_image_update_ns),
            'pixel_changes_by_eye':list(runtime.pixel_changes_by_eye),
            'rejected_foveated_events':runtime.rejected_foveated_events,
            'last_foveated_decode_error':runtime.last_foveated_decode_error,
            'foveated_samples':runtime.foveated_samples,
            'subscribed_streams':list(getattr(session,'subscribed',())) if service.state.value=='streaming' else [],
            'foveated_subscription_error':getattr(session,'foveated_subscription_error',None),
            'limited_image_subscription_error':getattr(session,'image_subscription_error',None),
            'effective_eye_association':runtime.association,
            'foveated_callback_hex':runtime.latest_foveated_record.hex() if runtime.latest_foveated_record is not None else None,
            'wearable_convergence':asdict(runtime.latest_convergence) if runtime.latest_convergence is not None else None,
            'mismatched_image_pairs':runtime.mismatched_image_pairs,
            'expired_image_samples':runtime.expired_image_samples,
            'expired_match_samples':runtime.expired_match_samples,
            'rejected_tracker_notifications':getattr(session,'rejected_tracker_notifications',0),
            'rejected_pause_notifications':getattr(session,'rejected_pause_notifications',0),
            'notified_output_frequency':getattr(session,'notified_output_frequency',None),
            'device_paused':getattr(session,'device_paused',None),
            'power_save_active':getattr(session,'power_save_active',None),
            'device_calibration_active':getattr(session,'device_calibration_active',None),
            'startup_frequency_outcome':getattr(session,'startup_frequency_outcome',None),
            'startup_calibration_outcome':getattr(session,'startup_calibration_outcome',None),
            'startup_calibration_rejection_status':getattr(session,'startup_calibration_rejection_status',None),
            'calibration_profile_observed':getattr(session,'device_calibration_profile_id',None) is not None,
            'queued_auxiliary_events':len(getattr(session,'auxiliary_events',())),
            'device_properties':dict(getattr(session,'device_properties',{})),
            'device_property_errors':dict(getattr(session,'device_property_errors',{})),
            'device_property_updates':dict(getattr(session,'device_property_updates',{})),
            'dropped_auxiliary_events':getattr(session,'dropped_auxiliary_events',0),
            'error_type':type(service.last_error).__name__ if service.last_error is not None else None,
        }
        properties = snapshot['device_properties'].pop('tracker_properties', getattr(session, 'tracker_properties', None))
        if properties is not None:
            snapshot['tracker_properties'] = {key: properties[key] for key in
                ('integration_type', 'platform_type', 'sub_platform_type', 'calibration_version') if key in properties}
        status_hid = getattr(service, 'prediction_status_hid', None)
        if status_hid is not None:
            snapshot['prediction_status_hid'] = status_hid.snapshot()
        columns = snapshot['device_properties'].pop('stream_columns', None)
        if columns is not None:
            snapshot['queried_stream_columns'] = {'stream_id':session.column_query_stream,
                                                  'column_ids':[row['column_id'] for row in columns]}
        stream_types = snapshot['device_properties'].pop('stream_types', None)
        if stream_types is not None:
            advertised = sorted({row['wire_id'] for row in stream_types})
            snapshot['advertised_stream_ids'] = advertised
            snapshot['requested_stream_ids_absent_from_catalog'] = sorted(set(session.streams).difference(advertised))
        modes = snapshot['device_properties'].get('advanced_output_frequencies')
        if modes is not None:
            snapshot['advanced_output_frequency_count'] = len(modes)
            snapshot['device_properties']['advanced_output_frequencies'] = modes[:10]
        monitor = getattr(getattr(service, 'calibration_dispatcher', None), 'changed_profile', None)
        if monitor is not None:
            snapshot['calibration_profile_save_pending'] = monitor.maintenance.pending is not None
            snapshot['calibration_profile_save_error'] = monitor.error
        from .tracker_state import TrackerState,tracker_runtime_record,observations_from_tracker_record
        observed=getattr(session,'tracker_state_result',None)
        snapshot['tracker_state_booleans']=None
        snapshot['tracker_state_boolean_error']=None
        snapshot['tracker_state_numeric']=None
        snapshot['queried_tracker_state']=None
        if isinstance(observed,TrackerState):
            try:
                record=tracker_runtime_record(observed)
                named=observations_from_tracker_record(record)
                snapshot['queried_tracker_state']={'power_save_active':named.power_save_active,
                    'device_paused':named.device_paused,'calibration_active':named.calibration_active}
                snapshot['tracker_state_booleans']=[{'field_id':identity,'value':bool(value) if present else None}
                    for identity,offset in ((0,8),(1,0),(2,24),(3,16),(8,32))
                    for value,present in (struct.unpack_from('<II',record,offset),)]
                value,present=struct.unpack_from('<II',record,40)
                snapshot['tracker_state_numeric']={'field_id':7,'value':value if present else None}
            except ValueError as error:snapshot['tracker_state_boolean_error']=str(error)
        self._publish_snapshot(snapshot)

    def _publish_snapshot(self,snapshot):
        encoded=json.dumps(snapshot,separators=(',',':'),allow_nan=False).encode('utf-8')
        with self._snapshot_lock:self._snapshot=encoded

    def _handle(self,client):
        client.settimeout(.5)
        _,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid!=os.getuid():return
        if _receive(client,len(_MAGIC))!=_MAGIC:return
        with self._snapshot_lock:body=self._snapshot
        client.sendall(_LENGTH.pack(len(body))+body)

def _receive(sock,size,deadline=None):
    data=bytearray()
    while len(data)<size:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Diagnostics request timed out')
            sock.settimeout(remaining)
        part=sock.recv(size-len(data))
        if not part:raise ValueError('Incomplete diagnostics response')
        data.extend(part)
    return bytes(data)

def read_status(*,directory=None,timeout=.5,module='eye'):
    if module not in ('eye','face'):raise ValueError('Invalid diagnostics module')
    path=(Path(directory) if directory is not None else frame_directory())/(module+'-diagnostics.sock')
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout);sock.connect(str(path))
        _,uid,_=struct.unpack('3i',sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid!=os.getuid():raise PermissionError('Diagnostics server belongs to a different user')
        sock.sendall(_MAGIC)
        size=_LENGTH.unpack(_receive(sock,_LENGTH.size,deadline))[0]
        if not 0<size<=_MAX_RESPONSE:raise ValueError('Invalid diagnostics response size')
        result=json.loads(_receive(sock,size,deadline))
        if not isinstance(result,dict) or result.get('schema')!=1 or result.get('module')!=module:raise ValueError('Unsupported diagnostics response')
        return result

def main(argv=None):
    parser=argparse.ArgumentParser(description='Read a running eye service diagnostic snapshot')
    parser.add_argument('--directory',help='Service socket directory (defaults to its runtime directory)')
    parser.add_argument('--module',choices=('eye','face'),default='eye',help='Service to query (default: eye)')
    args=parser.parse_args(argv)
    try:print(json.dumps(read_status(directory=args.directory,module=args.module),indent=2,sort_keys=True));return 0
    except (OSError,ValueError,RuntimeError) as error:
        print(f'Unable to read {args.module} diagnostics: {error}',file=sys.stderr);return 1

if __name__=='__main__':raise SystemExit(main())
