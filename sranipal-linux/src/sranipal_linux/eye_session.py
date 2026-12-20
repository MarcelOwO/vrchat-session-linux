# SPDX-License-Identifier: GPL-3.0-only
"""Reference-profile eye protocol handshake, independent of transport I/O.

Uses the ReVision-derived builders in eye_capture. USB control requests, device
identity discovery and hardware validation remain separate.
"""
from enum import Enum
from functools import partial
from collections import deque
import errno
import struct
import time
from .control_protocol import require_control_protocol, validate_calibration_command
from .advanced_frequency import frequency_hz, load_frequency, save_frequency
from .device_properties import decode_device_property, inspect_advanced_frequencies
from .tobii_commands import advanced_output_frequencies_query, advanced_output_frequency_query, advanced_output_frequency_set
from .tobii_protocol import ServiceProtocolError
from .tobii_status import PROTOCOL_STATE_ERROR, PROTOCOL_UNAUTHORIZED
from .calibration import CalibrationSession,CalibrationState,CalibrationResponseExpired,InvalidProfileRead
from .limited_image_conversion import LimitedImageAssembler,limited_image_from_fields
from .eye_capture import (Packet, protocol_upgrade_request, negotiated_protocol,
    authorization_challenge_request, authorization_response, ProtocolError)
from .tobii_commands import EYE_STREAM_IDS,TobiiCommand,stream_types_query,stream_subscribe,stream_unsubscribe,unit_information,feature_lock,tracker_state_query
from .tobii_protocol import decode_service_message,ServiceMessage
from .tracker_properties import tracker_properties_query
from .ppu_access import decode_ppu_state, ppu_state_query, ppu_challenge, ppu_authorization
from .time_sync import TimeSyncEstimator,sample_ctrl1_clock,sample_legacy_clock

class SessionState(str,Enum):
    NEW='new'
    NEGOTIATING='negotiating'
    PPU_STATE='ppu_state'
    PPU_CHALLENGING='ppu_challenging'
    PPU_AUTHORIZING='ppu_authorizing'
    UNIT_INFO='unit_info'
    TRACKER_PROPERTIES='tracker_properties'
    STARTUP_TRACKER_STATE='startup_tracker_state'
    DISCOVERING_STREAMS='discovering_streams'
    CHALLENGING='challenging'
    AUTHORIZING='authorizing'
    SYNCING_PROFILE='syncing_profile'
    SYNCING_FREQUENCY='syncing_frequency'
    SUBSCRIBING='subscribing'
    LOCKING='locking'
    STREAMING='streaming'
    STOPPING='stopping'
    CLOSED='closed'
    FAILED='failed'

class EyeSessionError(RuntimeError):pass

_PROPERTY_UPDATES={'advanced_output_frequency_update':'advanced_output_frequency','output_frequency_update':'output_frequency','enabled_eye_update':'enabled_eye'}

# The USB link continues to allocate IDs and submit the selected read-only
# queries. These states are also exposed in the service's startup diagnostics.
_METADATA_QUERIES = {
    1330: (tracker_properties_query, SessionState.TRACKER_PROPERTIES),
    1490: (tracker_state_query, SessionState.STARTUP_TRACKER_STATE),
    1200: (stream_types_query, SessionState.DISCOVERING_STREAMS),
}

# EyeCameraDevice startup worker calls wearable_data_subscribe (RVA 0x8f9e)
# before wearable_limited_image_subscribe (RVA 0x8fd8).
HTC_EYE_STREAMS = (0x505, 0x508)
# The platform service's PRP selector 11 reaches 0x621430 -> 0x63f8e0
# with internal selector 14, whose USB stream is 0x50b. The direct engine's
# selector mapping above is a different backend, not this device request.
PLATFORM_HTC_EYE_STREAMS = (0x505, 0x50b)

# Minimum fields required by the current limited-image and timed verbose
# wearable decoders. Whether the device supports this selection is unverified.
EYE_RUNTIME_FIELDS={
    0x508:(1,2,4,8,15),
    0x50b:(1,2,4,8,15),
    0x505:(1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,26,27),
}

def _reference_builder(builder,*args,**kwargs):
    def build(identity):
        from .control_backend import control_backend
        inner=decode_service_message(builder(*args,identity,**kwargs)[8:],backend=control_backend())
        return TobiiCommand(inner.opcode,identity,inner.payload)
    return build

class EyeSession:
    """Drive an already prepared reference-profile link, one request at a time.

    A timeout, required-request rejection or malformed handshake terminates
    the session. An explicit rejection of an optional foveated stream is recorded. The link remains owned by this object and closes on failure.
    """
    def __init__(self,link,*,response_profile,streams=None,stream_fields=None,expected_unit_serial=None,allow_partial_measurements=False,
                 optional_foveated=False, startup_calibration='off', restore_profile=None, persist_advanced_frequency=False,
                 discover_stream_types=False, allow_wearable_fallback=False, tracking_backend=None):
        if response_profile not in ('revision','platform-service'):
            raise ValueError('Select revision or platform-service response profile')
        if type(allow_partial_measurements) is not bool:raise ValueError('Partial measurement selection must be boolean')
        self.allow_partial_measurements=allow_partial_measurements
        from .tracking_numerics import tracking_numeric_backend
        self.tracking_numeric_backend=tracking_numeric_backend(tracking_backend)
        from .wire_backend import wire_backend
        self.payload_backend=wire_backend(getattr(link,'wire_backend',None))
        if expected_unit_serial is not None:
            if (not isinstance(expected_unit_serial,str) or not expected_unit_serial or
                len(expected_unit_serial)>4096 or not expected_unit_serial.isascii() or '\0' in expected_unit_serial):
                raise ValueError('Expected unit serial must be nonempty bounded ASCII')
        htc_streams = PLATFORM_HTC_EYE_STREAMS if response_profile == 'platform-service' else HTC_EYE_STREAMS
        self.limited_image_stream = htc_streams[1]
        if streams is None:
            streams = htc_streams if response_profile == 'platform-service' else (0x50b,0x505)
        streams=tuple(streams)
        if type(allow_wearable_fallback) is not bool or (allow_wearable_fallback and streams[:2] != htc_streams):
            raise ValueError('Wearable fallback requires gaze followed by limited images')
        self.allow_wearable_fallback = allow_wearable_fallback
        self.image_subscription_error = None
        if not streams or len(set(streams))!=len(streams) or any(type(x) is not int or x not in EYE_STREAM_IDS for x in streams):
            raise ValueError('Select distinct supported eye streams')
        if type(optional_foveated) is not bool or (optional_foveated and (0x509 not in streams or len(streams)<2)):
            raise ValueError('An optional foveated subscription requires a primary stream')
        self.optional_foveated=optional_foveated
        self.foveated_subscription_error=None
        self.startup_rejection = None
        if stream_fields is None:stream_fields={}
        if not isinstance(stream_fields,dict) or any(key not in streams for key in stream_fields):
            raise ValueError('Field selections must correspond to selected streams')
        field_selections={}
        for stream,fields in stream_fields.items():
            values=tuple(fields)
            stream_subscribe(1,stream,fields=values,backend=self.payload_backend)  # Validate before session owns I/O.
            field_selections[stream]=values
        if startup_calibration not in ('off', 'saved-profile', 'reference'):
            raise ValueError('Unknown startup calibration policy')
        self.discover_stream_types = discover_stream_types
        self.startup_calibration = startup_calibration
        self._startup_profile = restore_profile
        self.track_local_calibration = restore_profile is None
        self.startup_calibration_outcome = 'disabled' if startup_calibration == 'off' else 'pending'
        self.startup_calibration_rejection_status = None
        self.persist_advanced_frequency = persist_advanced_frequency
        self.startup_frequency_outcome = 'pending' if persist_advanced_frequency else 'disabled'
        self.frequency_write_unconfirmed = False
        self._saved_frequency = None
        self._advanced_write = None
        self._profile_deadline = None
        self._startup_calibration_write = False
        self._startup_metadata = None
        self.startup_profile_generation = None
        self.protocol_version = None
        self.ppu_state = None
        self.ppu_authorized = False
        self._image_access_open = False
        self._image_subscription_failure = None
        self.tracker_properties = None
        self.response_profile=response_profile
        self.expected_unit_serial=expected_unit_serial
        self.link=link;self.state=SessionState.NEW;self.pending=None;self.unit_info=None
        self.streams=streams;self.stream_fields=field_selections;self._stream_index=0;self.subscribed=[]
        self.startup_event_count = 0
        self.last_decoded_wearable_field_ids = None
        self.calibration=CalibrationSession(clock=getattr(link,'clock',time.monotonic),
            timeout=getattr(getattr(link,'broker',None),'timeout',30.0),backend=self.payload_backend,
            _native_lifecycle=response_profile == 'platform-service',
            validate_command=lambda command: validate_calibration_command(self.protocol_version, command))
        self.limited_images=LimitedImageAssembler(backend=self.payload_backend)
        self.time_sync=TimeSyncEstimator(backend=self.payload_backend)
        self.device_calibration_profile_id=None
        self.calibration_profile_generation=0
        self.device_calibration_active=None;self.calibration_notification_sequence=0
        self.tracker_state_pending=None;self.tracker_state_result=None;self.tracker_state_error=None
        self.tracker_state_completion=None
        self.column_query_stream = None
        self.device_property_pending=None;self.device_properties={};self.device_property_errors={}
        self.device_property_updates={}
        self.device_property_completions={}
        self.device_paused=None;self.power_save_active=None;self.notified_output_frequency=None
        self.rejected_tracker_notifications = 0
        self.rejected_pause_notifications=0
        self.auxiliary_events=deque();self.auxiliary_event_bytes=0;self.dropped_auxiliary_events=0

    def _request_control(self,builder):
        from .control_backend import use_control_backend
        with use_control_backend(self.payload_backend):
            return self.link.request(builder)

    def _send(self,builder,state):
        if self.pending is not None:raise EyeSessionError('A request is already pending')
        try:command=self._request_control(builder)
        except Exception:
            self.fail();raise
        self.pending=(command.message_id,command.opcode);self.state=state

    def describe_pending_request(self):
        """Identify the session operation without including a device payload."""
        if self.pending is None:
            return self.state.value
        identity, opcode = self.pending
        detail = f'{self.state.value}, opcode {opcode}, request {identity}'
        if self.state == SessionState.SUBSCRIBING:
            detail += f', stream 0x{self.streams[self._stream_index]:x}'
        elif self.state == SessionState.STOPPING and self.subscribed:
            detail += f', stream 0x{self.subscribed[-1]:x}'
        return detail

    def start(self):
        if self.state!=SessionState.NEW:raise EyeSessionError('Session already started')
        self._send(_reference_builder(protocol_upgrade_request),SessionState.NEGOTIATING)

    def _begin_platform_metadata(self):
        if self.payload_backend == 'rust':
            from .rust_startup_metadata import RustStartupMetadata
            self._startup_metadata = RustStartupMetadata(
                self.protocol_version, self.expected_unit_serial, bool(self.discover_stream_types))
        self._send(unit_information, SessionState.UNIT_INFO)

    def _close_startup_metadata(self):
        if self._startup_metadata is not None:
            self._startup_metadata.close()
            self._startup_metadata = None

    def _record_startup_tracker_state(self, state, observed):
        self.tracker_state_result = state
        # Absent getters leave any earlier asynchronous observations intact.
        if observed.device_paused is not None:
            self.device_paused = observed.device_paused
        if observed.power_save_active is not None:
            self.power_save_active = observed.power_save_active
        if observed.calibration_active is not None:
            self.device_calibration_active = observed.calibration_active

    def _accept_native_metadata(self, message):
        try:
            next_opcode, value = self._startup_metadata.accept(message.opcode, message.payload)
        except EyeSessionError as error:
            # Older protocols still identify the unit before the properties gate.
            if getattr(error, 'unit_info', None) is not None:
                self.unit_info = error.unit_info
            raise
        if message.opcode == 1420:
            self.unit_info = value
        elif message.opcode == 1330:
            self.tracker_properties = value
        elif message.opcode == 1490:
            self._record_startup_tracker_state(*value)
        elif message.opcode == 1200:
            self.device_properties['stream_types'] = value
        self.pending = None
        if next_opcode:
            self._send(*_METADATA_QUERIES[next_opcode])
        else:
            self._close_startup_metadata()
            self._begin_profile_sync()

    def accept(self,message):
        if not isinstance(message,ServiceMessage) or message.message_type!=0x52:
            raise EyeSessionError('Expected a service response')
        if self.pending!=(message.message_id,message.opcode):
            raise EyeSessionError('Unrelated or stale response')
        state=self.state
        optional_request=(state==SessionState.SUBSCRIBING and self.optional_foveated
                          and self.streams[self._stream_index]==0x509)
        denied_images = (state == SessionState.SUBSCRIBING and self.allow_wearable_fallback
                         and self.streams[self._stream_index] == self.limited_image_stream and 0x505 in self.subscribed
                         and message.status == PROTOCOL_UNAUTHORIZED)
        profile_refusal = (state == SessionState.SYNCING_PROFILE and
                           (message.opcode == 1110 or message.opcode == 1020 and message.status == PROTOCOL_STATE_ERROR))
        if message.status and not (optional_request or denied_images or profile_refusal) and state != SessionState.SYNCING_FREQUENCY:
            from .tobii_status import wire_status_name
            detail = self.describe_pending_request()
            name = wire_status_name(message.status)
            if state != SessionState.STOPPING:
                self.startup_rejection = dict(operation=state.value, opcode=message.opcode,
                                              request_id=message.message_id, wire_status=message.status,
                                              wire_status_hex=hex(message.status), status_name=name,
                                              accepted_streams=list(self.subscribed))
                if state == SessionState.SUBSCRIBING:
                    self.startup_rejection['stream'] = self.streams[self._stream_index]
            if state == SessionState.SYNCING_PROFILE:
                self._startup_calibration_write = message.opcode == 1020
                self.startup_calibration_outcome = 'rejected'
                self.startup_calibration_rejection_status = message.status
            error = EyeSessionError(f'Device rejected {detail} with status {message.status} ({message.status:#x}, {name})')
            if self._relock_failed_image_subscription(error):
                return
            self.fail()
            raise error
        packet=Packet(0,message.message_type,message.message_id,message.opcode,message.payload,b'\0\0' if message.payload else b'')
        try:
            if self._startup_metadata is not None:
                self._accept_native_metadata(message)
            elif state==SessionState.NEGOTIATING:
                self.protocol_version = negotiated_protocol(packet, response_profile=self.response_profile,backend=self.payload_backend)
                self.pending=None
                if self.response_profile == 'platform-service':
                    self._send(ppu_state_query, SessionState.PPU_STATE)
                else:
                    self._send(unit_information, SessionState.UNIT_INFO)
            elif state == SessionState.PPU_STATE:
                self.ppu_state = decode_ppu_state(message.payload,backend=self.payload_backend)
                self.pending = None
                if self.ppu_state.authorization_required:
                    self._send(lambda identity: ppu_challenge(identity, self.ppu_state.feature_id),
                               SessionState.PPU_CHALLENGING)
                else:
                    self._begin_platform_metadata()
            elif state == SessionState.PPU_CHALLENGING:
                self.pending = None
                self._send(lambda identity: ppu_authorization(identity, message.payload),
                           SessionState.PPU_AUTHORIZING)
            elif state == SessionState.PPU_AUTHORIZING:
                if message.payload:
                    raise EyeSessionError('Unexpected PPU authorization acknowledgment data')
                self.ppu_authorized = True
                self.pending = None
                self._begin_platform_metadata()
            elif state==SessionState.UNIT_INFO:
                from .eye_device_info import decode_unit_information
                fields = decode_unit_information(message.payload, response_profile=self.response_profile,backend=self.payload_backend)
                if not fields['serial']:
                    raise EyeSessionError('Unit serial is empty')
                if self.expected_unit_serial is not None and fields['serial'] != self.expected_unit_serial:
                    raise EyeSessionError('Eye unit serial does not match the selected device')
                self.unit_info = fields
                self.pending = None
                if self.response_profile == 'platform-service':
                    from .tracker_properties import tracker_properties_supported
                    if not tracker_properties_supported(self.protocol_version):
                        raise EyeSessionError(f'Tracker properties require protocol 65540 or newer; device selected {self.protocol_version}')
                    self._send(tracker_properties_query, SessionState.TRACKER_PROPERTIES)
                else:
                    self._send(_reference_builder(authorization_challenge_request), SessionState.CHALLENGING)
            elif state == SessionState.TRACKER_PROPERTIES:
                from .tracker_properties import decode_tracker_properties
                try:
                    properties = decode_tracker_properties(message,backend=self.payload_backend)
                except ServiceProtocolError as error:
                    raise ProtocolError(str(error)) from error
                if 'integration_type' not in properties:
                    raise ProtocolError('Tracker properties omitted integration_type')
                self.tracker_properties = properties
                self.pending = None
                self._send(tracker_state_query, SessionState.STARTUP_TRACKER_STATE)
            elif state == SessionState.STARTUP_TRACKER_STATE:
                from .tracker_state import decode_tracker_state, observations_from_tracker_record, tracker_runtime_record
                try:
                    state_reply = decode_tracker_state(message,backend=self.payload_backend)
                    observed = observations_from_tracker_record(tracker_runtime_record(state_reply,backend=self.payload_backend))
                except ValueError as error:
                    raise ProtocolError(str(error)) from error
                self._record_startup_tracker_state(state_reply, observed)
                self.pending = None
                self._begin_stream_discovery()
            elif state==SessionState.CHALLENGING:
                self.pending=None
                self._send(_reference_builder(authorization_response,packet,response_profile=self.response_profile),SessionState.AUTHORIZING)
            elif state==SessionState.AUTHORIZING:
                if message.payload:raise EyeSessionError('Unexpected authorization response data')
                self.pending=None
                if self.response_profile == 'platform-service':
                    self._image_access_open = True
                    self._subscribe_current()
                else:
                    self._begin_stream_discovery()
            elif state == SessionState.DISCOVERING_STREAMS:
                try:
                    self.device_properties['stream_types'] = decode_device_property(message,backend=self.payload_backend)
                except ServiceProtocolError as error:
                    raise EyeSessionError(f'Invalid stream catalogue (opcode 1200): {error}') from error
                self.pending = None
                self._begin_profile_sync()
            elif state == SessionState.SYNCING_PROFILE:
                if message.payload:
                    raise EyeSessionError('Unexpected startup calibration acknowledgment data')
                self.pending = None
                if message.status:
                    self._startup_calibration_write = False
                    self.startup_calibration_rejection_status = message.status
                    if message.opcode == 1020:
                        # The Windows Stop handler identifies this reply as calibration not started.
                        self.device_calibration_active = False
                        self._finish_profile_sync('stop_reported_inactive')
                    else:
                        self._finish_profile_sync('rejected')
                elif message.opcode == 1010:
                    from .tobii_commands import calibration_stop
                    self._send(calibration_stop, SessionState.SYNCING_PROFILE)
                elif message.opcode in (1020, 1110):
                    self._startup_calibration_write = False
                    self._finish_profile_sync('applied' if message.opcode == 1110 else 'cleared')
                else:
                    raise EyeSessionError('Unexpected startup calibration opcode')
            elif state == SessionState.SYNCING_FREQUENCY:
                self.pending = None
                self._startup_frequency_response(message)
            elif state==SessionState.SUBSCRIBING:
                if message.payload:raise EyeSessionError('Unexpected subscription response data')
                self.pending=None
                if denied_images:
                    self.image_subscription_error = message.status
                elif message.status:
                    self.foveated_subscription_error=message.status
                else:
                    self.subscribed.append(self.streams[self._stream_index])
                if self._image_access_open:
                    self._send(feature_lock, SessionState.LOCKING)
                else:
                    self._advance_subscription()
            elif state==SessionState.LOCKING:
                if message.payload:raise EyeSessionError('Unexpected feature lock response data')
                self.pending=None
                self._image_access_open = False
                if self._image_subscription_failure is not None:
                    raise self._image_subscription_failure
                if self.response_profile == 'platform-service':
                    self._advance_subscription()
                else:
                    self.state=SessionState.STREAMING
            elif state==SessionState.STOPPING:
                if message.payload:raise EyeSessionError('Unexpected unsubscribe response data')
                self.pending=None;self.subscribed.pop()
                if self.subscribed:self._send(lambda i:stream_unsubscribe(i,self.subscribed[-1]),SessionState.STOPPING)
                else:
                    if getattr(self.link,'platform_channel_open',False):
                        self.link.close_platform_channel(self.link.clock()+self.link.broker.timeout)
                    self.close()
            else:raise EyeSessionError('Response invalid for current state')
        except ProtocolError as error:
            if self._relock_failed_image_subscription(error):
                return
            self.fail()
            raise ProtocolError(f'{state.value} (opcode {message.opcode}, request {message.message_id}): {error}') from error
        except Exception as error:
            if self._relock_failed_image_subscription(error):
                return
            self.fail();raise

    @property
    def startup_calibration_write_pending(self):
        # Retain uncertainty across fail()/close() so a supervisor cannot
        # start a second session after losing a write or its acknowledgment.
        return self._startup_calibration_write

    def _begin_stream_discovery(self):
        if self.discover_stream_types:
            self._send(stream_types_query, SessionState.DISCOVERING_STREAMS)
        else:
            self._begin_profile_sync()

    def _begin_profile_sync(self):
        if self.startup_calibration == 'off':
            self._begin_frequency_sync()
            return
        from .local_calibration_profile import LocalCalibrationProfile
        serial = self.unit_info['serial']
        profile = self._startup_profile
        if profile is None:
            profile = LocalCalibrationProfile.for_device(serial).load(calibration=self.calibration)
        if profile is not None and (profile.device_identity != serial or profile.profile_id is None):
            raise EyeSessionError('Startup calibration profile does not match the identified tracker')
        self._startup_profile = profile
        if (profile is None or profile.profile_id == 0) and self.startup_calibration == 'saved-profile':
            # An empty Linux state directory is common on the first run.
            self._finish_profile_sync('preserved_device')
            return
        self.state = SessionState.SYNCING_PROFILE
        self._profile_deadline = self.calibration.clock() + self.calibration.timeout
        self._sync_observed_profile()

    def _sync_observed_profile(self):
        from .calibration_restore import startup_profile_action
        from .tobii_commands import calibration_apply, calibration_start
        if self.pending is not None:
            return
        if self.calibration.clock() >= self._profile_deadline:
            raise EyeSessionError('No tracker calibration profile ID observed before startup deadline')
        if self.device_calibration_profile_id is None:
            return
        profile = self._startup_profile
        action = startup_profile_action(self.device_calibration_profile_id, profile.profile_id if profile else 0,
                                        calibration=self.calibration)
        self.startup_profile_generation = self.calibration_profile_generation
        if action == 'unchanged':
            self._finish_profile_sync('unchanged')
            return
        if self.device_calibration_active is True:
            raise EyeSessionError('Tracker reports active calibration during startup profile synchronization')
        builder = calibration_start
        if action == 'apply':
            plan = profile.restore_plan(self)
            blob = plan.blob_for(self.unit_info['serial'], calibration=self.calibration)
            builder = partial(calibration_apply, blob=blob)
        self._startup_calibration_write = True
        self.startup_calibration_outcome = action + '_pending'
        self._send(builder, SessionState.SYNCING_PROFILE)

    def _finish_profile_sync(self, outcome):
        self._profile_deadline = None
        self.startup_calibration_outcome = outcome
        self._begin_frequency_sync()

    def _begin_frequency_sync(self):
        if self.persist_advanced_frequency:
            try:
                self._saved_frequency = load_frequency(self.unit_info['serial'], backend=self.payload_backend)
            except (ValueError, OSError):
                self.startup_frequency_outcome = 'invalid_saved_setting'
            else:
                if self._saved_frequency is not None:
                    self.startup_frequency_outcome = 'checking_capability'
                    self._send(advanced_output_frequencies_query, SessionState.SYNCING_FREQUENCY)
                    return
                self.startup_frequency_outcome = 'no_saved_rate'
        self._subscribe_current()

    def _startup_frequency_response(self, message):
        if message.opcode == 1660:
            self.frequency_write_unconfirmed = not message.status and bool(message.payload)
            self.startup_frequency_outcome = ('rejected' if message.status else
                                              'uncertain' if message.payload else 'applied')
        elif message.status:
            self.startup_frequency_outcome = 'unavailable'
        else:
            try:
                count, mode = inspect_advanced_frequencies(message, self._saved_frequency,
                                                          backend=self.payload_backend)
            except ServiceProtocolError:
                self.startup_frequency_outcome = 'invalid_advertisement'
            else:
                if self.startup_frequency_outcome == 'checking_capability':
                    if count > 1:
                        self.startup_frequency_outcome = 'selecting_rate'
                        self._send(advanced_output_frequencies_query, SessionState.SYNCING_FREQUENCY)
                        return
                    self.startup_frequency_outcome = 'unavailable'
                elif mode is None:
                    self.startup_frequency_outcome = 'rate_unavailable'
                else:
                    self.frequency_write_unconfirmed = True
                    self.startup_frequency_outcome = 'write_pending'
                    self._send(lambda i: advanced_output_frequency_set(i, mode, self._saved_frequency),
                               SessionState.SYNCING_FREQUENCY)
                    return
        self._subscribe_current()

    def _subscribe_current(self):
        stream=self.streams[self._stream_index]
        # Windows' PRP dispatcher brackets only limited-image subscriptions
        # with logical feature 1002 (device feature 1001). Gaze and the other
        # supported streams do not use this exchange.
        if self.response_profile == 'platform-service' and stream == self.limited_image_stream and not self._image_access_open:
            self._send(_reference_builder(authorization_challenge_request), SessionState.CHALLENGING)
            return
        self._send(lambda identity:stream_subscribe(identity,stream,fields=self.stream_fields.get(stream,())),SessionState.SUBSCRIBING)

    def _advance_subscription(self):
        self._stream_index += 1
        if self._stream_index < len(self.streams):
            self._subscribe_current()
        elif self.response_profile == 'revision':
            self._send(feature_lock, SessionState.LOCKING)
        else:
            self.state = SessionState.STREAMING

    def _relock_failed_image_subscription(self, error):
        if self.state != SessionState.SUBSCRIBING or not self._image_access_open:
            return False
        self._image_subscription_failure = error
        self.pending = None
        self._send(feature_lock, SessionState.LOCKING)
        return True

    def stop(self):
        if self.state!=SessionState.STREAMING:raise EyeSessionError('Stream is not active')
        if self.device_property_pending is not None:raise EyeSessionError('Device property query is pending')
        if self.tracker_state_pending is not None:raise EyeSessionError('Tracker state query is pending')
        if self.calibration.pending is not None:raise EyeSessionError('Calibration request is pending')
        if self.calibration.state!=CalibrationState.IDLE:
            raise EyeSessionError('Calibration must be stopped or reconciled before unsubscribing')
        self._send(lambda i:stream_unsubscribe(i,self.subscribed[-1]),SessionState.STOPPING)

    def calibrate(self,operation,*args,**kwargs):
        """Send one explicit calibration operation through the shared broker.

        This may modify device calibration when used with a real transport.
        Acknowledgments and errors are available on ``self.calibration``.
        """
        if self.state!=SessionState.STREAMING:raise EyeSessionError('Session is not ready')
        if self.device_property_pending is not None:raise EyeSessionError('Device property query is pending')
        if self.tracker_state_pending is not None:raise EyeSessionError('Tracker state query is pending')
        if operation not in ('start','stop','collect','discard','compute','retrieve','retrieve_changed_profile','apply','clear','set_lens_configuration'):
            raise ValueError('Unsupported calibration operation')
        if 'message_id' in kwargs:raise ValueError('Request identity is allocated by the broker')
        if self.calibration.pending is not None:raise EyeSessionError('Calibration request is pending')
        method=getattr(self.calibration,operation)
        try:return self._request_control(lambda identity:method(*args,message_id=identity,**kwargs))
        except Exception:
            if self.calibration.pending is not None:self.calibration.transport_failed()
            if getattr(self.link,'closed',False):self.fail()
            raise

    def query_tracker_state(self):
        """Explicitly request a diagnostic snapshot; never reconcile calibration.

        Device support, ordering and state freshness are not hardware verified.
        The caller must serialize access on the session owner thread.
        """
        if self.state!=SessionState.STREAMING:raise EyeSessionError('Session is not ready')
        if self.device_property_pending is not None:raise EyeSessionError('Device property query is pending')
        if self.tracker_state_pending is not None:raise EyeSessionError('Tracker state query is pending')
        if self.calibration.pending is not None:raise EyeSessionError('Calibration request is pending')
        require_control_protocol(self.protocol_version, 1490)
        self.tracker_state_result=None;self.tracker_state_error=None;self.tracker_state_completion=None
        try:command=self._request_control(tracker_state_query)
        except Exception:
            if getattr(self.link,'closed',False):self.fail()
            raise
        self.tracker_state_pending=(command.message_id,command.opcode)
        return command

    def query_device_property(self,name,stream_id=None):
        """Explicit owner-thread property read; no automatic request or retry."""
        from .tobii_commands import output_frequency_query,output_frequencies_query,enabled_eye_query
        from .tracker_properties import tracker_properties_query
        builders={'tracker_properties':tracker_properties_query, 'stream_types':stream_types_query,'advanced_output_frequency':advanced_output_frequency_query,
                  'advanced_output_frequencies':advanced_output_frequencies_query,'output_frequency':output_frequency_query,'output_frequencies':output_frequencies_query,'enabled_eye':enabled_eye_query}
        if name == 'stream_columns':
            from .stream_catalog import validate_column_stream
            from .tobii_commands import stream_columns_query
            validate_column_stream(stream_id)
            builders[name] = lambda identity: stream_columns_query(identity, stream_id)
        elif stream_id is not None:
            raise ValueError('Only stream_columns takes a stream ID')
        if name not in builders:raise ValueError('Unknown device property')
        if self.state!=SessionState.STREAMING:raise EyeSessionError('Session is not ready')
        if self.device_property_pending is not None or self.tracker_state_pending is not None or self.calibration.pending is not None:
            raise EyeSessionError('Another device control query is pending')
        if name in ('enabled_eye', 'tracker_properties'):
            require_control_protocol(self.protocol_version, 3170 if name == 'enabled_eye' else 1330)
        self.device_properties.pop(name,None);self.device_property_errors.pop(name,None)
        self.device_property_completions.pop(name,None)
        try:command=self._request_control(builders[name])
        except Exception:
            if getattr(self.link,'closed',False):self.fail()
            raise
        if name == 'stream_columns':
            self.column_query_stream = stream_id
        self.device_property_pending=(name,command.message_id,command.opcode)
        return command

    def set_output_frequency(self,value):
        """Explicit configuration write; acknowledgment requires a readback."""
        from .tobii_commands import output_frequency_set
        validated=output_frequency_set(1,value,backend=self.payload_backend) # Reject invalid values before I/O.
        requested=struct.unpack('>i',validated.payload[5:])[0]/65536
        return self._submit_property_update('output_frequency',requested,lambda identity:output_frequency_set(identity,value))

    def set_advanced_output_frequency(self, value):
        if self.frequency_write_unconfirmed:
            raise EyeSessionError('Previous advanced frequency write has no confirmed outcome')
        return self._submit_property_update('advanced_output_frequency', frequency_hz(value),
                                            advanced_output_frequencies_query)

    def set_enabled_eye(self,value):
        """Set the source tracker enum (1,2,3); labels and live support unknown."""
        from .tobii_commands import enabled_eye_set
        enabled_eye_set(1,value,backend=self.payload_backend)
        require_control_protocol(self.protocol_version, 3160)
        return self._submit_property_update('enabled_eye',value,lambda identity:enabled_eye_set(identity,value))

    def _submit_property_update(self,name,requested,builder):
        if self.state!=SessionState.STREAMING:raise EyeSessionError('Session is not ready')
        if self.device_property_pending is not None or self.tracker_state_pending is not None or self.calibration.pending is not None:
            raise EyeSessionError('Another device control query is pending')
        key=name+'_update'
        self.device_property_completions.pop(key,None)
        self.device_properties.pop(name,None)
        self.device_property_errors.pop(key,None)
        self.device_property_updates[name]={'requested':requested,'outcome':'uncertain'}
        try:command=self._request_control(builder)
        except Exception:
            if getattr(self.link,'closed',False):self.fail()
            raise
        self.device_property_updates[name]['outcome']='pending'
        self.device_property_pending=(key,command.message_id,command.opcode)
        return command

    def synchronize_ctrl1_clock(self,deadline,*,clock_ns=time.monotonic_ns):
        """Explicitly sample a device selected by the caller as ctrl1-capable.

        This performs a USB control read. It is not automatically invoked and
        does not establish that the selected device uses compatible units.
        """
        if self.state!=SessionState.STREAMING:raise EyeSessionError('Stream is not active')
        return sample_ctrl1_clock(self.link.transport,self.time_sync,deadline,clock_ns=clock_ns)

    def synchronize_usb_clock(self, method, deadline):
        """Sample the selected USB clock with host timestamps taken by its native owner."""
        if self.state != SessionState.STREAMING:
            raise EyeSessionError('Stream is not active')
        try:
            sample = self.link.transport.read_tracker_clock_sample(method, deadline)
        except OSError as error:
            if method == 'ctrl1' and error.errno == errno.ETIMEDOUT:
                return False
            raise
        return self.time_sync.update(*sample)

    def synchronize_legacy_clock(self,deadline,*,clock_ns=time.monotonic_ns):
        """Explicitly sample the legacy path, which includes a USB OUT request."""
        if self.state!=SessionState.STREAMING:raise EyeSessionError('Stream is not active')
        return sample_legacy_clock(self.link.transport,self.time_sync,deadline,clock_ns=clock_ns)

    def _accept_advanced_update(self, message):
        update = self.device_property_updates['advanced_output_frequency']
        if message.status:
            update.update(outcome='rejected', device_status=message.status)
            self.frequency_write_unconfirmed = False
        elif message.opcode == 1670:
            try:
                _, mode = inspect_advanced_frequencies(message, update['requested'], backend=self.payload_backend)
                if mode is None:
                    raise ValueError('Requested rate has no selectable advertised mode')
            except ValueError as error:
                update.update(outcome='rejected', error=str(error))
            else:
                self.frequency_write_unconfirmed = True
                cmd = self._request_control(lambda i: advanced_output_frequency_set(i, mode, update['requested']))
                self._advanced_write = (cmd.message_id, cmd.opcode)
                update['mode'] = mode
                return
        elif message.payload:
            update.update(outcome='uncertain', error='Unexpected frequency acknowledgment payload')
        else:
            self.frequency_write_unconfirmed = False
            update.update(outcome='acknowledged', device_status=0)
            if self.persist_advanced_frequency:
                try:
                    save_frequency(self.unit_info['serial'], update['requested'], backend=self.payload_backend)
                except OSError as error:
                    update.update(saved=False, save_error=str(error))
                else:
                    update['saved'] = True
        # The endpoint's operation ID belongs to the initial list request.
        name, identity, opcode = self.device_property_pending
        self.device_property_completions[name] = (identity, opcode)
        self.device_property_pending = self._advanced_write = None

    def _accept_response(self,message):
        pending=self.calibration.pending
        if pending is not None and (message.message_id,message.opcode)==(pending.command.message_id,pending.command.opcode):
            reply = message.calibration_reply()
            try:
                self.calibration.accept(reply)
            except (CalibrationResponseExpired, InvalidProfileRead):
                return  # Handle the operation result while tracking continues.
            if reply.stop_reported_inactive:
                self.device_calibration_active = False
        elif self.device_property_pending is not None and (self._advanced_write or self.device_property_pending[1:]) == (message.message_id,message.opcode):
            if self.device_property_pending[0] == 'advanced_output_frequency_update':
                self._accept_advanced_update(message)
                return
            name=self.device_property_pending[0];self.device_property_pending=None
            self.device_property_completions[name]=(message.message_id,message.opcode)
            if name in _PROPERTY_UPDATES:
                update=self.device_property_updates[_PROPERTY_UPDATES[name]];update['device_status']=message.status
                update['outcome']='rejected' if message.status else 'uncertain' if message.payload else 'acknowledged'
            else:
                try:self.device_properties[name]=decode_device_property(message,backend=self.payload_backend)
                except ServiceProtocolError as error:self.device_property_errors[name]=str(error)
        elif self.tracker_state_pending==(message.message_id,message.opcode):
            from .tracker_state import decode_tracker_state
            self.tracker_state_pending=None;self.tracker_state_completion=(message.message_id,message.opcode)
            try:self.tracker_state_result=decode_tracker_state(message,backend=self.payload_backend)
            except ServiceProtocolError as error:self.tracker_state_error=str(error)
        else:self.accept(message)

    def _accept_event(self,packet):
        message=packet.message
        # Windows uses N for property notifications and S for stream data.
        # Older revision-profile replays also used S for property observations.
        is_notification = (message.message_type == 0x4e or
                           (self.response_profile == 'revision' and message.message_type == 0x53))
        if is_notification and message.opcode in (1040,1050,1640,1680,3020,3030,3110,3220):
            try:
                if message.status:
                    raise ValueError('Tracker notification has nonzero status')
                if message.opcode in (1640,1680):
                    from .device_properties import decode_output_frequency_notification
                    value = decode_output_frequency_notification(message.payload, opcode=message.opcode,backend=self.payload_backend)
                elif message.opcode in (3110,3220):
                    from .calibration_profile_event import decode_uint32_notification
                    value = decode_uint32_notification(message.payload,backend=self.payload_backend)
            except ValueError:
                # The Windows USB input loop continues after a rejected event.
                # A failure to parse a required handshake reply remains terminal.
                if self.response_profile != 'platform-service':
                    raise
                self.rejected_tracker_notifications += 1
                return
            if message.opcode in (1640,1680):
                self.notified_output_frequency = value
            elif message.opcode==3220:
                if self.device_calibration_profile_id != value:
                    self.calibration_profile_generation += 1
                self.device_calibration_profile_id = value
                if self.state == SessionState.SYNCING_PROFILE:
                    self._sync_observed_profile()
            elif message.opcode in (1040,1050):
                # Observation only: an unsolicited event cannot
                # establish the outcome of an in-flight request.
                self.device_calibration_active=(message.opcode==1040)
                self.calibration_notification_sequence+=1
            elif message.opcode in (3020,3030):
                self.power_save_active=(message.opcode==3020)
            else:
                if value not in (0,1):
                    self.rejected_pause_notifications+=1
                    return
                self.device_paused=bool(value)
        elif message.message_type == 0x53 and message.opcode in self.subscribed:return packet
        else:
            # Many control/status notifications share the unsolicited
            # event channel. Preserve bounded raw evidence without
            # interpreting it as image or wearable data.
            size=len(message.payload)+24
            while self.auxiliary_events and (len(self.auxiliary_events)>=64 or self.auxiliary_event_bytes+size>1024*1024):
                removed=self.auxiliary_events.popleft()
                self.auxiliary_event_bytes-=len(removed.message.payload)+24
                self.dropped_auxiliary_events+=1
            if size<=1024*1024:
                self.auxiliary_events.append(packet);self.auxiliary_event_bytes+=size
            else:self.dropped_auxiliary_events+=1

    def poll(self,deadline):
        """Advance the handshake through a ServiceLink and return stream events."""
        if self.state in (SessionState.CLOSED,SessionState.FAILED):
            raise EyeSessionError('Session is no longer active')
        self.startup_event_count = 0
        try:
            batch=self.link.poll(deadline)
            if any((p.message_id,p.opcode)==self.pending for p in batch.expired_requests):
                if self.state == SessionState.SYNCING_FREQUENCY:
                    self.startup_frequency_outcome = 'uncertain' if self.frequency_write_unconfirmed else 'query_timed_out'
                    self.pending = None
                    self._subscribe_current()
                else:
                    error = EyeSessionError(f'Device response timed out ({self.describe_pending_request()}); device state is unknown')
                    if not self._relock_failed_image_subscription(error):
                        raise error
            pending=self.calibration.pending
            if pending is not None and any((p.message_id,p.opcode)==(pending.command.message_id,pending.command.opcode) for p in batch.expired_requests):
                self.calibration.transport_failed('Calibration profile retrieval timed out')
            if any((p.message_id,p.opcode)==self.tracker_state_pending for p in batch.expired_requests):
                self.tracker_state_completion=self.tracker_state_pending
                self.tracker_state_pending=None;self.tracker_state_error='Tracker state query timed out'
            prop=self.device_property_pending
            if prop is not None and any((p.message_id,p.opcode)==(self._advanced_write or prop[1:]) for p in batch.expired_requests):
                self.device_property_pending=None;self.device_property_errors[prop[0]]='Device property query timed out'
                self.device_property_completions[prop[0]]=prop[1:]
                if prop[0] in _PROPERTY_UPDATES:
                    was_read = prop[0] == 'advanced_output_frequency_update' and self._advanced_write is None
                    self.device_property_updates[_PROPERTY_UPDATES[prop[0]]]['outcome'] = 'failed' if was_read else 'uncertain'
                    self._advanced_write = None
            packets = getattr(batch, 'ordered_packets', None)
            if packets is None:
                # Older link implementations expose only the two grouped lists.
                from .tobii_link import UsbServiceMessage
                packets = [UsbServiceMessage(0, message) for _, message in batch.responses]
                packets.extend(batch.events)
            events = []
            for packet in packets:
                if packet.message.message_type == 0x52:
                    self._accept_response(packet.message)
                    if self.state == SessionState.CLOSED:
                        return ()
                elif self.state != SessionState.STOPPING:
                    event = self._accept_event(packet)
                    if event is not None:
                        # Startup events form a prefix, even when this read
                        # also contains the feature-lock acknowledgment.
                        if self.state != SessionState.STREAMING:
                            self.startup_event_count += 1
                        events.append(event)
            if self.state == SessionState.SYNCING_PROFILE and self.pending is None:
                self._sync_observed_profile()
            return tuple(events)
        except Exception:
            self.fail();raise

    def drain_auxiliary_events(self):
        """Return unrecognized notifications in arrival order, then clear them."""
        events=tuple(self.auxiliary_events);self.auxiliary_events.clear();self.auxiliary_event_bytes=0
        return events

    def decode_event(self,packet):
        """Decode a subscribed image or wearable event without assuming timing.

        The returned image and measurement samples use their own source clock
        fields. Association and image resampling remain separate concerns.
        """
        from .tobii_link import UsbServiceMessage
        from .tobii_wearable import decode_wearable_payload
        from .eye_measurements import measurements_from_wearable
        from .eye_capture import decode_image
        if not isinstance(packet,UsbServiceMessage):raise TypeError('Expected a framed USB event')
        message=packet.message
        startup_image = message.opcode == self.limited_image_stream and self.state in (SessionState.SUBSCRIBING, SessionState.LOCKING)
        if self.state!=SessionState.STREAMING and not startup_image:
            raise EyeSessionError('Stream subscriptions are not active')
        if message.message_type!=0x53 or message.status:
            raise EyeSessionError('Invalid unsolicited stream event')
        if message.opcode not in self.subscribed:raise EyeSessionError('Event is not from a subscribed stream')
        if message.opcode==0x505:
            return measurements_from_wearable(decode_wearable_payload(message.payload,backend=self.payload_backend),backend=self.tracking_numeric_backend,payload_backend=self.payload_backend)
        if message.opcode==0x509:
            from .tobii_foveated import decode_foveated_payload, foveated_native_record
            from .tobii_foveated_callback import foveated_callback_record
            fields=decode_foveated_payload(message.payload,backend=self.payload_backend)
            native=foveated_native_record(fields,backend=self.payload_backend)
            return foveated_callback_record(native,backend=self.payload_backend)
        if message.opcode in (0x508, self.limited_image_stream):
            from .limited_image_event import decode_limited_image_fields
            return decode_limited_image_fields(message.payload,backend=self.payload_backend)
        return decode_image(Packet(packet.direction,message.message_type,message.message_id,message.opcode,message.payload,b'\0\0'))

    def decode_verbose_event(self,packet):
        """Decode a complete wearable event including inferred-layout combined data."""
        from .tobii_link import UsbServiceMessage
        from .tobii_wearable import decode_wearable_payload
        from .eye_measurements import verbose_from_wearable
        if self.state!=SessionState.STREAMING:raise EyeSessionError('Stream subscriptions are not active')
        if not isinstance(packet,UsbServiceMessage):raise TypeError('Expected a framed USB event')
        message=packet.message
        if (message.message_type!=0x53 or message.status or
            message.opcode!=0x505 or message.opcode not in self.subscribed):
            raise EyeSessionError('Not a subscribed wearable event')
        return verbose_from_wearable(decode_wearable_payload(message.payload,backend=self.payload_backend),allow_partial=self.allow_partial_measurements,
                                     backend=self.tracking_numeric_backend,payload_backend=self.payload_backend)

    def decode_timed_htc_sample(self,packet):
        """Project a wearable event using the most recent estimated offset.

        The composed service/HTC layout and ctrl1 clock relationship remain
        experimental; this does not assert image association or live parity.
        """
        from .tobii_link import UsbServiceMessage
        from .tobii_wearable import decode_wearable_payload
        from .eye_measurements import htc_sample_from_wearable
        if self.state!=SessionState.STREAMING:raise EyeSessionError('Stream subscriptions are not active')
        if self.time_sync.offset is None:raise EyeSessionError('No accepted clock synchronization sample')
        if not isinstance(packet,UsbServiceMessage):raise TypeError('Expected a framed USB event')
        message=packet.message
        if (message.message_type!=0x53 or message.status or
            message.opcode!=0x505 or message.opcode not in self.subscribed):
            raise EyeSessionError('Not a subscribed wearable event')
        fields = decode_wearable_payload(message.payload,backend=self.payload_backend)
        self.last_decoded_wearable_field_ids = sorted({field.field_id for field in fields})
        return htc_sample_from_wearable(fields,clock_offset=self.time_sync.offset,
                                         allow_partial=self.allow_partial_measurements,backend=self.tracking_numeric_backend,payload_backend=self.payload_backend)

    def decode_limited_pair(self,packet):
        """Return a source-policy pair when both limited image buffers exist.

        Callers must inspect pair.same_frame before associating measurements;
        the original service can pair buffers with different frame numbers.
        """
        fields=self.decode_event(packet)
        if packet.message.opcode not in (0x508, self.limited_image_stream):raise EyeSessionError('Expected a limited-image event')
        return self.limited_images.push(limited_image_from_fields(fields,backend=self.payload_backend))

    def _clear_device_observations(self):
        self._close_startup_metadata()
        self.last_decoded_wearable_field_ids = None
        self.tracker_state_completion=None
        if self.device_property_pending is not None and self.device_property_pending[0] in _PROPERTY_UPDATES:
            self.device_property_updates[_PROPERTY_UPDATES[self.device_property_pending[0]]]['outcome']='uncertain'
        self._advanced_write = None
        self.column_query_stream = None
        self.device_property_pending=None;self.device_properties.clear();self.device_property_errors.clear()
        self.device_property_completions.clear()
        self.limited_images.reset()
        self.time_sync.reset()
        self.device_calibration_profile_id=None
        self.device_calibration_active=None;self.calibration_notification_sequence=0
        self.tracker_state_pending=None;self.tracker_state_result=None;self.tracker_state_error=None
        self.device_paused=None;self.power_save_active=None;self.notified_output_frequency=None
        self.auxiliary_events.clear();self.auxiliary_event_bytes=0

    def _close_link(self, state):
        self.pending = None
        self.state = state
        try:
            self.calibration._release_native()
        finally:
            self.link.close()

    def fail(self):
        self._clear_device_observations()
        if self.calibration.state not in (CalibrationState.IDLE,CalibrationState.DISCONNECTED):
            self.calibration.transport_failed()
        elif self.calibration.state==CalibrationState.IDLE:self.calibration.disconnect()
        self._close_link(SessionState.FAILED)

    def close(self):
        if self.state == SessionState.CLOSED:
            return
        self._clear_device_observations()
        self.calibration.disconnect()
        self._close_link(SessionState.CLOSED)
