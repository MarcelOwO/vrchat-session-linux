"""Explicit experimental eye service launcher; no device I/O on import."""
from contextlib import ExitStack
import argparse
import copy
import errno
import hmac
import math
import os
import signal
import sys
import time
from .dashboard_settings import EyeSettings
from .eye_discovery_backend import eye_discovery_backend, pin_eye_discovery
from .gaze_filter import camera_gaze_time

def positive(value):
    try:result=float(value)
    except ValueError as error:raise argparse.ArgumentTypeError('Expected a number') from error
    if not math.isfinite(result) or result<=0:raise argparse.ArgumentTypeError('Expected a positive finite number')
    return result

def _stop_requested(args):
    requested = getattr(args, '_stop_requested', None)
    return requested is not None and bool(requested())

def channel(value):
    if value=='auto':return value
    try:result=int(value)
    except ValueError as error:raise argparse.ArgumentTypeError('Select 0..11 or auto') from error
    if not 0<=result<12:raise argparse.ArgumentTypeError('Select 0..11 or auto')
    return result

def parser():
    p=argparse.ArgumentParser(description='Run the experimental eye pipeline on an explicitly selected device. Hardware behavior is not verified.')
    p.add_argument('--device',required=True,help='Tobii /dev/bus/usb/BBB/DDD node, or auto for a unique sysfs match')
    from .eye_discovery import usb_hub_port
    p.add_argument('--headset-hub',type=usb_hub_port,help='Limit automatic eye USB and HTC HID selection to descendants of one physical USB hub, e.g. 1-2.3')
    p.add_argument('--device-sysfs',help='Select the exact USB sysfs name when --device auto is used')
    p.add_argument('--runtime-outputs', choices=('python', 'rust'),
                   help='Choose the codec for hosted SDK data and size polling')
    p.add_argument('--runtime-control', choices=('python', 'rust'),
                   help='Choose the codec for SDK contexts, module lifecycle and properties')
    p.add_argument('--runtime-transport', choices=('python', 'rust'),
                   help='Choose the socket transport for the SDK master and liveness ports')
    p.add_argument('--runtime-callbacks', choices=('python', 'rust'),
                   help='Choose the transport backend for hosted and file-backed SDK callbacks')
    p.add_argument('--runtime-registry', choices=('python', 'rust'),
                   help='Choose the module lifecycle backend for the hosted SDK')
    p.add_argument('--rust-eye-prediction', action='store_true',
                   help='Run camera-based SDK eye prediction and hosted expression processing in Rust')
    p.add_argument('--device-wait',type=positive,help='Wait up to this many seconds for eye USB enumeration and device access, including the paired HID on reconnect')
    p.add_argument('--unit-serial',help='Require this Tobii unit-information serial before authorization')
    p.add_argument('--channel',required=True,type=channel,help='Platform USB channel index 0..11, or auto for the first locally unused slot')
    p.add_argument('--info-method',required=True,choices=('read','query'),help='Read a prepared device-info reply, or request device metadata and read the reply')
    p.add_argument('--response-profile',required=True,choices=('revision','platform-service'))
    p.add_argument('--subscription-fields',choices=('explicit','service-empty'),default='explicit',
                   help='Request the prototype field list, or reproduce the original USB service empty list')
    p.add_argument('--clock-method',required=True,choices=('ctrl1','legacy','auto'),help='Auto probes ctrl1; legacy fallback sends a USB OUT request')
    from .eye_runtime import DEFAULT_ASSOCIATION
    from .timed_eye_capture import ASSOCIATIONS
    p.add_argument('--association',default=DEFAULT_ASSOCIATION,choices=ASSOCIATIONS,
                   help='htc-buffer uses the original stereo buffer. wearable-only publishes tracker measurements without subscribing to eye images.')
    p.add_argument('--max-image-age',type=positive,help='Drop stale latest-image pairs after this many seconds since arrival')
    p.add_argument('--max-match-age',type=positive,help='Drop stale matching-frame-id inputs after this many seconds since arrival')
    p.add_argument('--max-measurement-age',type=positive,help='Return calibration-needed status as unavailable after this many seconds without an eye measurement')
    p.add_argument('--max-clock-age',type=positive,help='Maximum age in seconds of the selected clock-offset sample for timed eye output')
    p.add_argument('--sync-interval',type=positive,required=True,help='Clock sampling interval in seconds')
    p.add_argument('--io-timeout',type=positive,default=.25,help='Per-poll deadline in seconds')
    p.add_argument('--shutdown-timeout',type=positive,default=3.,help='Maximum acknowledged shutdown time in seconds')
    p.add_argument('--require-fresh-output', action='store_true',
                   help='Exit 2 if the timed trial ends without a fresh SDK publication or is interrupted')
    p.add_argument('--duration',type=positive,help='Optional maximum run time in seconds')
    recovery = p.add_mutually_exclusive_group()
    recovery.add_argument('--reconnect',action='store_true',help='Retry a disconnected USB read at the specified topology and unit serial')
    recovery.add_argument('--reconnect-after-streaming', action='store_true',
                          help='Bind reconnects to the first streaming tracker’s USB port and unit serial')
    p.add_argument('--serve-before-eye', action='store_true',
                   help='Serve the facial tracker on the combined host while waiting for the first eye device')
    p.add_argument('--reconnect-interval',type=positive,default=1.,help='Seconds between reconnect attempts')
    p.add_argument('--reconnect-attempts',type=int,default=0,help='Maximum retries after disconnect or missing device; 0 means unlimited')
    p.add_argument('--enable-parameter-api',action='store_true',help='Expose gaze sensitivity on the standalone local control socket')
    p.add_argument('--time-sync-api',action='store_true',help='Accept local requests for an additional clock sample')
    from .runtime_host import add_runtime_port_options
    add_runtime_port_options(p)
    p.add_argument('--device-control-api',action='store_true',help='Enable explicit same-user device property queries and updates')
    p.add_argument('--time-sync-attempts',type=int,help='Maximum requested samples (1 to 999). Defaults to 999 when hosted or 1 when standalone.')
    p.add_argument('--record-clock-offsets',action='store_true',help='Include per-event SDK clock offsets in a timed eye capture')
    p.add_argument('--record-eye-events',metavar='PATH',help='Create a service-format capture of processed tracking events, including eye images')
    p.add_argument('--record-eye-predictions', metavar='PATH',
                   help='Write private JSONL of raw model outputs, validity and filter state for eyelid diagnosis; no images')
    p.add_argument('--diagnostics',action='store_true',help='Enable same-user read-only service status socket')
    p.add_argument('--include-foveated',action='store_true',help='Subscribe to the optional 0x509 stream and expose its callback record in diagnostics')
    p.add_argument('--include-convergence',action='store_true',help='Request additional experimental convergence fields (device support unverified)')
    p.add_argument('--allow-partial-measurements',action='store_true',help='Clear validity for missing fields instead of rejecting partial wearable samples')
    p.add_argument('--eye-image-api',action='store_true',help='Publish the native image API payload in standalone mode (included with --runtime-ports)')
    p.add_argument('--allow-wearable-fallback',action='store_true',
                   help='Keep the accepted wearable stream if the device explicitly denies limited images')
    p.add_argument('--calibration-console',action='store_true',help='Accept explicit calibration commands on standard input')
    p.add_argument('--calibration-api',action='store_true',help='Enable the experimental local calibration control socket after streaming starts')
    p.add_argument('--startup-calibration',choices=('off','saved-profile','reference'),
                   help='Synchronize before eye subscriptions. Hosted/API default: saved-profile. Reference also clears a nonzero device profile when local state is empty.')
    profiles=p.add_mutually_exclusive_group()
    profiles.add_argument('--calibration-restore-archive',help='Linux calibration archive with an observed profile ID for post-stop restore')
    profiles.add_argument('--calibration-restore-file',help='Explicit Windows calibration.setpm to consider after calibration stops')
    p.add_argument('--calibration-restore-serial',help='Source tracker serial (required for Windows profiles, optional cross-check for Linux archives)')
    p.add_argument('--calibration-no-local-profile',action='store_true',help='Explicitly use the no-local-profile stop policy; no profile is restored')
    hid = p.add_mutually_exclusive_group()
    hid.add_argument('--wake-on-discovery', action='store_true',
                     help='During automatic USB discovery, maintain the HTC status exchange if a matching status HID appears')
    hid.add_argument('--hid-node',help='HTC /dev/hidrawN or auto for a unique control HID; sends keepalive responses')
    p.add_argument('--desktop-eye-power', action='store_true',
                   help='Use the desktop power exchange at startup and on enabled settings polls')
    p.add_argument('--hid-sysfs',help='Select the exact HTC HID USB topology when --hid-node auto is used')
    p.add_argument('--hid-serial-file',help='Require the HTC HID serial bytes stored in this file')
    p.add_argument('--prediction-status', action='store_true',
                   help='Send predictor status on the verified HTC control HID while processing eye frames')
    p.add_argument('--hid-request-status',action='store_true',help='Send an initial HTC status request (requires --hid-node)')
    return p

def _load_restore_profile(args):
    from .wire_backend import wire_backend
    native = args.response_profile == 'platform-service' and wire_backend() == 'rust'
    if args.calibration_restore_archive:
        from .calibration_results import CalibrationArchive
        if native:
            from .rust_calibration_profile import load_archive
            return load_archive(args.calibration_restore_archive, bound=True, device_identity=args.calibration_restore_serial)
        profile = CalibrationArchive.load_bound(args.calibration_restore_archive)
        if args.calibration_restore_serial is not None and args.calibration_restore_serial != profile.device_identity:
            raise ValueError('Archive format or device identity mismatch')
        return profile
    from .windows_calibration_profile import WindowsCalibrationProfile
    if native:
        from .rust_calibration_profile import load_windows
        return load_windows(args.calibration_restore_file, device_identity=args.calibration_restore_serial)
    return WindowsCalibrationProfile.load(args.calibration_restore_file, device_identity=args.calibration_restore_serial)


@pin_eye_discovery
def run(args,*,transport_factory=None,pipeline_factory=None,link_factory=None,session_factory=None,
        service_factory=None,clock=time.monotonic,clock_ns=time.monotonic_ns,sleep=time.sleep):
    """Run once or supervise explicitly configured, identity-bound reconnects."""
    options=dict(transport_factory=transport_factory,pipeline_factory=pipeline_factory,link_factory=link_factory,
                 session_factory=session_factory,service_factory=service_factory,clock=clock,clock_ns=clock_ns,sleep=sleep)
    if getattr(args, 'rust_eye_prediction', False):
        if args.association == 'wearable-only':
            raise ValueError('--rust-eye-prediction requires an eye image association')
        if pipeline_factory is not None:
            raise ValueError('Choose the Rust eye predictor or a custom pipeline factory')
        from .rust_eye_predictor import RustEyePredictor
        with ExitStack() as owned:
            options['pipeline_factory'] = lambda: owned.enter_context(RustEyePredictor())
            return _run(args, options)
    return _run(args, options)


def _start_desktop_host(host, ports):
    host.start(*ports)
    if host.desktop_eye_enabled_at_start is False:
        print('Eye tracking is disabled. Run sranipal-linux-dashboard and select "Use eye tracking".',
              file=sys.stderr, flush=True)


def _run(args, options):
    clock, sleep = options['clock'], options['sleep']
    if args.desktop_eye_power and (not args.wake_on_discovery or args.runtime_ports is None):
        raise ValueError('--desktop-eye-power requires --wake-on-discovery and --runtime-ports')
    pipeline_factory = options['pipeline_factory']
    requested_registry = getattr(args, 'runtime_registry', None)
    requested_callbacks = getattr(args, 'runtime_callbacks', None)
    requested_outputs = getattr(args, 'runtime_outputs', None)
    requested_control = getattr(args, 'runtime_control', None)
    requested_transport = getattr(args, 'runtime_transport', None)
    if args.runtime_ports is not None:
        from .rust_callback_hub import callback_backend
        from .rust_sdk_outputs import sdk_output_backend
        from .rust_sdk_control import sdk_control_backend
        from .rust_master_transport import sdk_transport_backend
        from .runtime_module_registry import runtime_registry_backend
        options['registry_backend'] = runtime_registry_backend(requested_registry)
        options['callback_backend'] = callback_backend(requested_callbacks)
        options['output_backend'] = sdk_output_backend(requested_outputs)
        options['control_backend'] = sdk_control_backend(requested_control)
        options['transport_backend'] = sdk_transport_backend(requested_transport)
    elif requested_outputs is not None:
        raise ValueError('--runtime-outputs requires --runtime-ports')
    elif requested_control is not None:
        raise ValueError('--runtime-control requires --runtime-ports')
    elif requested_transport is not None:
        raise ValueError('--runtime-transport requires --runtime-ports')
    elif requested_callbacks is not None:
        raise ValueError('--runtime-callbacks requires --runtime-ports')
    elif requested_registry is not None:
        raise ValueError('--runtime-registry requires --runtime-ports')
    if args.runtime_ports is not None or args.enable_parameter_api:
        from .gaze_filter import GazeSensitivity
        options['gaze_setting'] = GazeSensitivity()
    if args.prediction_status:
        if not (args.hid_node or args.wake_on_discovery):
            raise ValueError('--prediction-status requires --hid-node or --wake-on-discovery')
        from .eye_status import PredictorStatusState
        options['predictor_status_state'] = PredictorStatusState()
    if args.record_clock_offsets and not args.record_eye_events:
        raise ValueError('--record-clock-offsets requires --record-eye-events')
    if args.calibration_restore_archive or args.calibration_restore_file:
        if not args.calibration_restore_serial and not args.calibration_restore_archive:
            raise ValueError('Windows calibration restore requires the source serial')
        if args.unit_serial and args.calibration_restore_serial and args.unit_serial != args.calibration_restore_serial:
            raise ValueError('Unit serial and calibration profile serial must match')
        if not (args.calibration_api or (args.runtime_ports is not None and not args.calibration_console)):
            raise ValueError('Calibration restore requires a calibration API')
        profile = _load_restore_profile(args)
        if args.unit_serial is not None and args.unit_serial != profile.device_identity:
            raise ValueError('Unit serial and calibration profile serial must match')
        args = copy.copy(args)
        args.calibration_restore_serial = args.unit_serial = profile.device_identity
        options['restore_profile'] = profile
    learn_identity = args.reconnect_after_streaming
    early_host = getattr(args, 'serve_before_eye', False)
    if early_host and not ((learn_identity or args.reconnect) and args.runtime_ports is not None
                           and args.device == 'auto' and args.device_wait is not None):
        raise ValueError('--serve-before-eye requires --runtime-ports, a reconnect policy and '
                         'automatic USB discovery with --device-wait')
    if early_host:
        from .runtime_host import validate_runtime_ports
        validate_runtime_ports(args.runtime_ports)
    if not args.reconnect and not learn_identity:return _run_once(args,**options)
    if args.device != 'auto' or args.calibration_console:
        raise ValueError('Reconnect requires automatic USB selection without console calibration')
    if not learn_identity and (not (args.device_sysfs or args.headset_hub) or not args.unit_serial):
        raise ValueError('Reconnect requires auto device, USB device or hub topology and unit serial, without console calibration')
    if args.hid_node and (args.hid_node!='auto' or not (args.hid_sysfs or args.headset_hub) or not args.hid_serial_file):
        raise ValueError('HID reconnect requires auto HID, HID device or hub topology and a HID serial file')
    if args.hid_serial_file and not args.hid_node:raise ValueError('--hid-serial-file requires --hid-node')
    if not math.isfinite(args.reconnect_interval) or args.reconnect_interval<=0 or args.reconnect_attempts<0:
        raise ValueError('Invalid reconnect policy')
    from .eye_discovery import EyeDeviceNotFound,HidDeviceNotFound
    from .usb_transport import EyeUsbDisconnected
    from .hid_control import HidDisconnected
    from .hid_keepalive import HidKeepaliveDisconnected
    if args.hid_serial_file:options['expected_hid_serial']=_read_hid_serial(args.hid_serial_file)
    deadline=None if args.duration is None else clock()+args.duration
    from .eye_reconnect import create_eye_reconnect
    supervisor = create_eye_reconnect(learn_identity, args.reconnect_attempts, args.reconnect_interval)
    pipeline = None
    def retained_pipeline():
        # Prediction-module lifetime spans camera reconnects. Construct lazily
        # after validation; the verified unit identity still gates every stream.
        nonlocal pipeline
        if pipeline is None:
            from .eye_pipeline import EyePipeline
            pipeline = (pipeline_factory or EyePipeline)()
        return pipeline
    options['pipeline_factory'] = retained_pipeline
    def remember_device(candidate, serial, hid_port, hid_serial):
        supervisor.bind(candidate.sysfs_name, serial, hid_port, hid_serial)

    runtime_host = None
    if args.runtime_ports is not None:
        def recover_runtime_host(service):
            nonlocal runtime_host
            if runtime_host is None:
                from .runtime_host import RuntimeHost
                runtime_host = RuntimeHost(service, external_face=True, external_face_input=True, announce=True,
                                           desktop_eye_settings=EyeSettings.from_environment(),
                                           registry_backend=options['registry_backend'], callback_backend=options['callback_backend'],
                                           output_backend=options['output_backend'], control_backend=options['control_backend'],
                                           transport_backend=options['transport_backend'])
                _start_desktop_host(runtime_host, args.runtime_ports)
            elif runtime_host.service is not service:
                runtime_host.replace_service(service)
            return runtime_host
        options['runtime_host_factory'] = recover_runtime_host
        def prepare_runtime_host(service):
            if runtime_host is not None:
                # Restore client settings before the first recovered frame.
                # Requests see a starting producer until it reaches streaming.
                runtime_host.replace_service(service, preparing=True)
            return runtime_host
        options['runtime_host_prepare'] = prepare_runtime_host

    try:
        if early_host:
            recover_runtime_host(None)
            master, alive = runtime_host.ports
            print(f'ViveSR runtime listening on loopback master={master} alive={alive}; waiting for eye tracker.',
                  file=sys.stderr, flush=True)
        while True:
            stopped = _stop_requested(args)
            remaining = None if stopped or deadline is None else deadline - clock()
            status = supervisor.start(stopped, args.require_fresh_output, remaining)
            if status is not None:
                return status
            attempts, bound_device = supervisor.snapshot()
            current = copy.copy(args)
            current.reconnect = True
            if bound_device is not None:
                current.device_sysfs, current.unit_serial, learned_hid_port, learned_hid_serial = bound_device
                if current.wake_on_discovery:
                    current.wake_on_discovery = False
                    if learned_hid_port is not None:
                        current.hid_node = 'auto'
                        current.hid_sysfs = learned_hid_port
                        current.hid_request_status = True
                        options['expected_hid_serial'] = learned_hid_serial
            if args.record_eye_events and attempts:
                current.record_eye_events = f'{args.record_eye_events}.part{attempts+1}'
            if args.record_eye_predictions and attempts:
                current.record_eye_predictions = f'{args.record_eye_predictions}.part{attempts+1}'
            if remaining is not None:
                current.duration = remaining
            try:
                return _run_once(current, overall_deadline=deadline,
                                 wait_for_first=early_host and attempts == 0,
                                 on_first_stream=remember_device if learn_identity and bound_device is None else None,
                                 **options)
            except (EyeDeviceNotFound,HidDeviceNotFound,EyeUsbDisconnected,HidDisconnected,HidKeepaliveDisconnected):
                remaining = None if deadline is None else deadline - clock()
                delay = supervisor.retry(remaining)
                if delay is None:
                    raise
                _wait_for_retry(args, delay, sleep)
    except KeyboardInterrupt:return 2 if args.require_fresh_output else 0
    finally:
        try:
            if runtime_host is not None:
                runtime_host.close()
        finally:
            supervisor.close()


def _wait_for_retry(args, delay, sleep):
    if not getattr(args, '_stop_requested', None):
        sleep(delay)
        return
    # Python resumes sleep after a handled signal. Check the graceful-stop flag
    # during long reconnect delays so a stopped service never starts another scan.
    while delay > 0 and not _stop_requested(args):
        interval = min(delay, .1)
        sleep(interval)
        delay -= interval


def _read_hid_serial(path):
    with open(path,'rb') as source:serial=source.read(1027)
    if serial.endswith(b'\r\n'):serial=serial[:-2]
    elif serial.endswith(b'\n'):serial=serial[:-1]
    if not 1<=len(serial)<=255 or not all(0x21<=byte<=0x7e for byte in serial):
        raise ValueError('HID serial file must contain bounded printable ASCII without whitespace')
    return serial

def _run_once(args,*,transport_factory=None,pipeline_factory=None,link_factory=None,session_factory=None,
              service_factory=None,clock=time.monotonic,clock_ns=time.monotonic_ns,overall_deadline=None,
              expected_hid_serial=None,restore_profile=None,on_first_stream=None,wait_for_first=False,sleep=time.sleep,predictor_status_state=None,
              gaze_setting=None,runtime_host_factory=None,runtime_host_prepare=None,registry_backend=None,callback_backend=None,
              output_backend=None,control_backend=None,transport_backend=None):
    """Run until interrupted or duration expires; perform I/O only when called."""
    trial = getattr(args, '_trial_progress', None)
    if trial:
        trial.enter('validate_configuration')
    # Reject configuration before opening a device.
    runtime_ports = getattr(args, 'runtime_ports', None)
    from .runtime_host import validate_runtime_ports
    validate_runtime_ports(runtime_ports)
    runtime_host = None
    wearable_only = args.association == 'wearable-only'
    if args.allow_wearable_fallback and args.association != 'htc-buffer':
        raise ValueError('--allow-wearable-fallback requires the htc-buffer image association')
    if wearable_only and (args.eye_image_api or args.prediction_status or args.include_foveated):
        raise ValueError('Wearable-only acquisition supplies no images, predictor status or foveated stream')
    if wearable_only and args.record_eye_predictions:
        raise ValueError('--record-eye-predictions requires an image association')
    if args.channel!='auto' and (type(args.channel) is not int or not 0<=args.channel<12):raise ValueError('Invalid channel')
    attempts=getattr(args,'time_sync_attempts',None)
    if attempts is None:attempts=999 if runtime_ports is not None else 1
    if type(attempts) is not int or not 1<=attempts<=999:raise ValueError('Expected 1 to 999 time-sync attempts')
    if attempts!=1 and not args.time_sync_api and runtime_ports is None:
        raise ValueError('Time-sync attempts require --time-sync-api or --runtime-ports')
    for value in (args.sync_interval,args.io_timeout,args.shutdown_timeout):
        if isinstance(value,bool) or not math.isfinite(value) or value<=0:raise ValueError('Invalid timeout')
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration<=0):raise ValueError('Invalid duration')
    if args.wake_on_discovery and (args.device != 'auto' or args.device_wait is None or
                                   (args.reconnect and not args.reconnect_after_streaming)):
        raise ValueError('--wake-on-discovery requires automatic eye USB discovery with --device-wait; supervised recovery requires --reconnect-after-streaming')
    if args.hid_request_status and not args.hid_node:raise ValueError('Initial HID status request requires an explicit HID node')
    if args.hid_sysfs and args.hid_node!='auto':raise ValueError('--hid-sysfs requires --hid-node auto')
    if args.hid_serial_file and not args.hid_node:raise ValueError('--hid-serial-file requires --hid-node')
    if args.device_wait is not None and (args.device!='auto' or
        isinstance(args.device_wait,bool) or not math.isfinite(args.device_wait) or args.device_wait<=0):
        raise ValueError('--device-wait requires auto eye discovery and a positive finite timeout')
    if expected_hid_serial is None and args.hid_serial_file:expected_hid_serial=_read_hid_serial(args.hid_serial_file)
    if args.calibration_console and args.calibration_api:raise ValueError('Select one calibration control interface')
    if args.max_image_age is not None and args.association!='latest-image':raise ValueError('Image age limit requires latest-image association')
    if args.max_match_age is not None and args.association!='matching-frame-id':raise ValueError('Match age limit requires matching-frame-id association')
    if args.subscription_fields not in ('explicit','service-empty'):raise ValueError('Invalid subscription field profile')
    if args.subscription_fields=='service-empty' and args.include_convergence:
        raise ValueError('Cannot explicitly request convergence with the service-empty field profile')
    if args.max_measurement_age is not None and (isinstance(args.max_measurement_age,bool) or
        not isinstance(args.max_measurement_age,(int,float)) or not math.isfinite(args.max_measurement_age) or args.max_measurement_age<=0):
        raise ValueError('Maximum measurement age must be finite and positive')
    profile_path=args.calibration_restore_file or args.calibration_restore_archive
    if bool(profile_path)!=bool(args.calibration_restore_serial):
        raise ValueError('Calibration restore requires both the profile path and its source serial')
    hosted_calibration = runtime_ports is not None and not args.calibration_console
    calibration_enabled = args.calibration_api or hosted_calibration
    if args.calibration_no_local_profile and (not calibration_enabled or profile_path):
        raise ValueError('No-local-profile policy requires a calibration API and no restore profile')
    startup_calibration = args.startup_calibration
    if startup_calibration is None:
        startup_calibration = 'saved-profile' if calibration_enabled and not args.calibration_no_local_profile else 'off'
    if args.calibration_no_local_profile and startup_calibration != 'off':
        raise ValueError('No-local-profile policy conflicts with startup profile synchronization')
    expected_serial=args.unit_serial or args.calibration_restore_serial
    if expected_serial is not None and (not expected_serial or len(expected_serial)>4096 or
                                        not expected_serial.isascii() or '\0' in expected_serial):
        raise ValueError('Unit serial must be nonempty bounded ASCII')
    if args.unit_serial is not None and not args.unit_serial:raise ValueError('Unit serial must not be empty')
    if args.device_sysfs and args.device!='auto':raise ValueError('--device-sysfs requires --device auto')
    hub=args.headset_hub
    if hub is not None:
        from .eye_discovery import usb_hub_port
        prefix=usb_hub_port(hub)+"."
        if args.device!='auto' or args.hid_node not in (None,'auto'):
            raise ValueError('--headset-hub requires automatic selection for each requested interface')
        if any(port and not port.startswith(prefix) for port in (args.device_sysfs,args.hid_sysfs)):
            raise ValueError('Selected interface topology is outside --headset-hub')
    from .eye_clock import create_eye_clock
    clock_policy = create_eye_clock()
    from .wire_backend import wire_backend
    selected_wire_backend = wire_backend()
    if selected_wire_backend == 'rust' and args.response_profile == 'platform-service':
        from .rust_startup_metadata import library as startup_metadata_library
        startup_metadata_library()
        from .rust_calibration import library as calibration_library
        calibration_library()
        if calibration_enabled or args.calibration_console or startup_calibration != 'off':
            from .rust_calibration_profile import library as profile_library
            profile_library()
    discovery_backend = eye_discovery_backend()
    candidate=None
    device_node=args.device
    if device_node=='auto' and args.device_wait is None:
        if trial: trial.enter('discover_eye_usb')
        from .eye_discovery import discover_eye_usb,select_eye_usb
        candidate=select_eye_usb(discover_eye_usb(),sysfs_name=args.device_sysfs,hub=hub)
    hid_node=args.hid_node
    hid_port = args.hid_sysfs
    def select_scoped_hid(port):
        from .eye_discovery import select_status_hid
        return select_status_hid(usb_topology=port, hub=hub,
                                 allow_fd_fallback=not args.reconnect_after_streaming)

    if hid_node=='auto':
        from .eye_discovery import HidDeviceNotFound
        if trial: trial.enter('select_htc_hid')
        while True:
            if wait_for_first and _stop_requested(args):
                return 2 if args.require_fresh_output else 0
            try:
                selected_hid = select_scoped_hid(hid_port)
                break
            except HidDeviceNotFound:
                if not wait_for_first:
                    raise
                remaining = .2 if overall_deadline is None else min(.2, overall_deadline - clock())
                if remaining <= 0:
                    raise
                sleep(remaining)
        hid_node, hid_port = selected_hid.node, selected_hid.usb_topology
    from .eye_pipeline import EyePipeline
    from .eye_service import EyeService,EyeServiceState
    from .eye_session import EyeSession,EYE_RUNTIME_FIELDS,HTC_EYE_STREAMS,PLATFORM_HTC_EYE_STREAMS
    from .tobii_status import PROTOCOL_UNAUTHORIZED
    from .gaze_numerics import create_gaze_smoother, gaze_numeric_backend
    selected_gaze_backend = gaze_numeric_backend() if gaze_setting is not None else None
    from .tracking_numerics import tracking_numeric_backend
    selected_tracking_backend = tracking_numeric_backend()
    if clock_policy.backend == 'rust' and selected_wire_backend == 'rust':
        from .rust_time_sync import prepare_wearable_clock_gate
        prepare_wearable_clock_gate()
    from .usb_backend import usb_backend
    usb_backend()  # Separate native I/O opt-in, checked before device startup.
    from .hid_backend import hid_backend
    selected_hid_backend = hid_backend()
    from .keepalive_backend import keepalive_backend
    if not args.desktop_eye_power and keepalive_backend() == 'rust' and selected_hid_backend != 'rust':
        raise ValueError('Rust keepalive requires SRANIPAL_LINUX_HID=rust')
    from .tobii_link import ServiceLink
    from .usb_transport import LinuxEyeUsb,EyeUsbDisconnected,EyeUsbNodePermissionDenied
    from .hid_keepalive import HidKeepaliveDisconnected
    from .hid_control import HidDisconnected
    pipeline_factory=pipeline_factory or EyePipeline
    link_factory=link_factory or ServiceLink;session_factory=session_factory or EyeSession;service_factory=service_factory or EyeService
    if trial: trial.enter('load_eye_pipeline')
    pipeline = None if wearable_only else pipeline_factory()
    transport=None;link=None;service=None;hid=None;keepalive=None
    desktop_power = None
    capture_file = prediction_file = None
    try:
        if _stop_requested(args):return 2 if args.require_fresh_output else 0
        if args.record_eye_predictions:
            prediction_file = open(args.record_eye_predictions, 'x',
                                   opener=lambda path, flags: os.open(path, flags, 0o600))
        if args.record_eye_events:
            capture_file = open(args.record_eye_events, 'xb', opener=lambda path, flags: os.open(path, flags, 0o600))
            if args.record_clock_offsets:
                from .timed_eye_capture import write_header
                write_header(capture_file, args.association, allow_partial=args.allow_partial_measurements)
        hid_serial = None
        prediction_status_sender = None

        def discovery_power_signal(phase):
            def cancelled():
                return _stop_requested(args) or clock() >= wait_until
            result = desktop_power.signal(cancelled, phase=phase)
            if result is None and not _stop_requested(args):
                raise TimeoutError('Desktop eye power exceeded the USB discovery deadline')
            return result

        def start_keepalive(node, port, request_status):
            nonlocal hid, hid_serial, keepalive, prediction_status_sender, desktop_power
            from .hid_control import LinuxHid
            from .hid_keepalive import HidKeepaliveWorker
            if trial: trial.enter('verify_htc_hid')
            hid=LinuxHid(node,writable=True)
            if port is not None:
                hid.require_usb_port(port)
            hid.require_status_usage()
            hid_serial=hid.serial_bytes()
            if expected_hid_serial is not None and not hmac.compare_digest(hid_serial,expected_hid_serial):
                raise ValueError('HID serial does not match the selected device')
            if args.prediction_status:
                from .prediction_status_hid import PredictionStatusHid
                prediction_status_sender = PredictionStatusHid(node, port, hid_serial)
            if args.desktop_eye_power:
                from .desktop_eye_power import DesktopEyePower
                hid.close()
                desktop_power = DesktopEyePower(port, hid_serial, clock=clock)
                if trial:
                    trial.worker = desktop_power
                    trial.enter('start_htc_desktop_power')
                result = discovery_power_signal('startup')
                if result not in (0, None):
                    raise RuntimeError(f'HTC desktop eye power startup returned status {result}')
                return
            keepalive=HidKeepaliveWorker(hid,hid_serial,request_status=request_status,clock=clock,own_transport=True)
            if trial:
                trial.worker = keepalive
                trial.enter('start_htc_keepalive')
            keepalive.start();keepalive.wait_ready(args.io_timeout)
        wait_until = None if args.device_wait is None else clock() + args.device_wait
        if wait_until is not None and overall_deadline is not None:
            wait_until = min(wait_until, overall_deadline)
        if hid_node:
            wait_for_paired_hid = (wait_until is not None and args.reconnect and args.hid_node == 'auto'
                                   and hid_port is not None and expected_hid_serial is not None)
            while True:
                try:
                    start_keepalive(hid_node, hid_port, args.hid_request_status)
                    break
                except PermissionError as error:
                    # udev may publish the returning hidraw node before granting access.
                    # After acquisition a status request could already have been sent.
                    if not wait_for_paired_hid or hid is not None or error.errno not in (errno.EACCES, errno.EPERM):
                        raise
                    remaining = wait_until - clock()
                    if remaining <= 0:
                        raise
                    sleep(min(.2, remaining))
                    if _stop_requested(args):
                        return 2 if args.require_fresh_output else 0
                    if clock() >= wait_until:
                        raise
                    hid_node = select_scoped_hid(hid_port).node

        def open_transport(selected):
            if trial: trial.enter('claim_eye_usb')
            node = selected.device_node if selected is not None else device_node
            if transport_factory is not None:
                return transport_factory(node)
            return LinuxEyeUsb(node, expected_topology=selected.topology if selected else None,
                               response_profile=args.response_profile)

        if args.device_wait is None:
            transport = open_transport(candidate)
        else:
            from .eye_discovery import (discover_eye_usb, select_eye_usb, EyeDeviceNotFound,
                                        discover_eye_status_hid, select_eye_hid, HidDeviceNotFound)
            port = args.device_sysfs
            desktop_find_attempts = 0
            def renew_discovery_window():
                # Empty scans may continue until cancellation. The first
                # matching USB node gets one bounded window for opening it.
                nonlocal wait_until
                wait_until = clock() + args.device_wait
                if overall_deadline is not None:
                    wait_until = min(wait_until, overall_deadline)
            while True:
                if _stop_requested(args):return 2 if args.require_fresh_output else 0
                wake_open_error = None
                if args.wake_on_discovery and hid is None:
                    try:
                        selected_hid = select_eye_hid(discover_eye_status_hid(), hub=hub)
                    except HidDeviceNotFound:
                        pass  # An already enumerated Tobii tracker can proceed without local HID.
                    else:
                        try:
                            start_keepalive(selected_hid.node, selected_hid.usb_topology, True)
                            hid_port = selected_hid.usb_topology
                        except (PermissionError, HidDisconnected) as error:
                            if hid is not None:
                                raise
                            # A warm USB tracker is usable even when its HTC
                            # node has not appeared in the local device namespace.
                            wake_open_error = error
                if args.desktop_eye_power and hid is None:
                    if wait_for_first and wake_open_error is None:
                        renew_discovery_window()
                    remaining = wait_until - clock()
                    if remaining <= 0:
                        if wake_open_error is not None:
                            raise wake_open_error
                        raise HidDeviceNotFound('No matching VIVE Pro control HID for desktop eye power')
                    sleep(min(.2, remaining))
                    continue
                if _stop_requested(args):return 2 if args.require_fresh_output else 0
                if keepalive is not None:keepalive.check()
                if trial:
                    trial.enter('wait_for_eye_usb')
                    trial.observe_hid()
                try:
                    if desktop_power is not None:
                        # The Windows camera startup checks EnableEyeFeature once.
                        # FindDevice then checks it again before each enumeration.
                        desktop_find_attempts += 1
                        status = discovery_power_signal('discovery')
                        if status is None:
                            return 2 if args.require_fresh_output else 0
                        if status != 0:
                            raise EyeDeviceNotFound(f'Desktop eye discovery returned power status {status}')
                    candidate=select_eye_usb(discover_eye_usb(),sysfs_name=port,hub=hub)
                    if wait_for_first:
                        renew_discovery_window()
                        wait_for_first = False
                    # Sysfs may appear before the node or its user ACL. Stay on
                    # the selected physical port even if the node is renumbered.
                    port = candidate.sysfs_name
                    transport = open_transport(candidate)
                    break
                except (EyeDeviceNotFound, EyeUsbDisconnected, EyeUsbNodePermissionDenied) as error:
                    # A device can vanish during open or interface claim. No
                    # tracking command has been submitted at this point.
                    if (wait_for_first and wake_open_error is None and desktop_power is None
                            and isinstance(error, EyeDeviceNotFound)):
                        renew_discovery_window()
                    remaining=wait_until-clock()
                    if remaining<=0:
                        if wake_open_error is not None and isinstance(error, EyeDeviceNotFound):
                            raise wake_open_error from error
                        raise
                    if desktop_power is None:
                        sleep(min(.2,remaining))
                    else:
                        retry_at = min(wait_until, clock() + 2.)
                        while (delay := retry_at - clock()) > 0 and not _stop_requested(args):
                            sleep(min(.1, delay))
                        if _stop_requested(args):
                            return 2 if args.require_fresh_output else 0
                        if desktop_find_attempts >= 5 or clock() >= wait_until:
                            raise
        if trial: trial.enter('read_device_info')
        deadline=clock()+args.io_timeout
        if args.info_method=='query':device_info=transport.query_device_info(deadline)
        elif args.info_method=='read':device_info=transport.read_device_info(deadline)
        else:raise ValueError('Invalid device-info method')
        if trial: trial.enter('select_clock')
        selected_clock=(transport.probe_clock_method(clock()+args.io_timeout)
                        if args.clock_method=='auto' else args.clock_method)
        if trial: trial.enter('open_platform_channel')
        selected_channel=transport.next_unused_channel() if args.channel=='auto' else args.channel
        link_options={'backend':selected_wire_backend} if link_factory is ServiceLink else {}
        link=link_factory(transport,platform_channel=selected_channel,clock=clock,**link_options)
        link.open_platform_channel(clock()+args.io_timeout)
        streams = (0x505,) if wearable_only else (
            PLATFORM_HTC_EYE_STREAMS if args.response_profile == 'platform-service' else HTC_EYE_STREAMS)
        fields = {stream:EYE_RUNTIME_FIELDS[stream] for stream in streams} if args.subscription_fields=='explicit' else {}
        if args.include_convergence:fields[0x505]=(*fields[0x505],28,29)
        if args.include_foveated:
            streams+= (0x509,)
            if args.subscription_fields=='explicit':
                fields[0x509]=(1,2,3,4,5,6)
        session_options=dict(response_profile=args.response_profile,streams=streams,stream_fields=fields,
                             tracking_backend=selected_tracking_backend)
        if args.allow_wearable_fallback:
            session_options['allow_wearable_fallback'] = True
        if runtime_ports is not None:
            session_options['discover_stream_types'] = True
        if runtime_ports is not None or getattr(args, 'device_control_api', False):
            session_options['persist_advanced_frequency'] = True
        if startup_calibration != 'off':
            session_options['startup_calibration'] = startup_calibration
            if restore_profile is not None:
                session_options['restore_profile'] = restore_profile
        if args.include_foveated:session_options['optional_foveated']=True
        if args.allow_partial_measurements:session_options['allow_partial_measurements']=True
        if expected_serial is not None:session_options['expected_unit_serial']=expected_serial
        if trial: trial.enter('prepare_eye_service')
        session=session_factory(link,**session_options)
        smoother=create_gaze_smoother(gaze_setting, backend=selected_gaze_backend) if gaze_setting is not None else None
        def gaze_clock():
            return camera_gaze_time(clock_ns())
        service=service_factory(session,clock_method=selected_clock,association=args.association,
            sync_interval=args.sync_interval,pipeline=pipeline,clock=clock,clock_ns=clock_ns,
            gaze_smoother=smoother,gaze_clock=gaze_clock if smoother is not None else None,
            publish_eye_image=(runtime_ports is not None and not wearable_only) or args.eye_image_api,
            max_image_age=args.max_image_age,max_match_age=args.max_match_age,max_measurement_age=args.max_measurement_age,
            max_clock_age=args.max_clock_age,clock_policy=clock_policy)
        service.desktop_eye_power = desktop_power
        if runtime_host_prepare is not None:
            runtime_host = runtime_host_prepare(service)
        service.discovery_backend = discovery_backend
        service.usb_device_info = device_info
        service.facial_input_status = lambda: (None if runtime_host is None else runtime_host.facial_input_status())
        if prediction_file is not None:
            service.runtime.enable_prediction_diagnostics(stream=prediction_file)
        if prediction_status_sender is not None:
            service.prediction_status_hid = prediction_status_sender
            def active_predictors():
                if runtime_host is None:
                    return frozenset(), 0
                return runtime_host.tracking_status_modules()
            service.runtime.configure_tracking_status(prediction_status_sender, clock_ns=clock_ns,
                state=predictor_status_state, active_modules=active_predictors if runtime_ports is not None else None)
        if capture_file is not None:
            service.event_capture = capture_file
            service.record_clock_offsets = args.record_clock_offsets
        if args.enable_parameter_api:service.enable_parameter_api()
        if getattr(args,'device_control_api',False):service.enable_device_control_api()
        if args.time_sync_api:
            if attempts==1:service.enable_timesync_api()
            else:service.enable_timesync_api(attempt_limit=attempts)
        elif runtime_ports is not None:
            service.timesync_attempt_limit=attempts
        if args.diagnostics:
            service.hid_keepalive = desktop_power or keepalive
            service.enable_diagnostics()
        console=None
        if args.calibration_console:
            from .calibration_console import CalibrationConsole
            console=CalibrationConsole(service,sys.stdout);console.help()
        if trial: trial.enter('start_protocol_negotiation')
        service.start();end=None if args.duration is None else clock()+args.duration
        if overall_deadline is not None:end=overall_deadline if end is None else min(end,overall_deadline)
        def stop_streaming():
            service.stop();stop_at=clock()+args.shutdown_timeout
            while service.state==EyeServiceState.STOPPING and clock()<stop_at:
                service.step(min(stop_at,clock()+args.io_timeout))
            if service.state!=EyeServiceState.CLOSED:raise TimeoutError('Acknowledged shutdown did not complete')

        interrupted = False
        calibration_api_started=False
        stream_announced = False
        try:
            while not _stop_requested(args) and (end is None or clock()<end):
                if trial and service.state == EyeServiceState.STARTING:
                    trial.observe_protocol(session)
                    trial.enter(session.describe_pending_request())
                if keepalive is not None:keepalive.check()
                service.step(clock()+args.io_timeout)
                if trial and service.state == EyeServiceState.STREAMING:
                    trial.enter('streaming')
                try:
                    if on_first_stream is not None and service.state == EyeServiceState.STREAMING:
                        on_first_stream(candidate, session.unit_info['serial'], hid_port, hid_serial)
                        on_first_stream = None
                    if calibration_enabled and not calibration_api_started and service.state==EyeServiceState.STREAMING:
                        service.enable_calibration_api(restore_profile=restore_profile,
                                                       no_local_profile=args.calibration_no_local_profile)
                        calibration_api_started=True
                    if runtime_ports is not None and not stream_announced and service.state == EyeServiceState.STREAMING:
                        if runtime_host is None:
                            if runtime_host_factory is None:
                                from .runtime_host import RuntimeHost
                                runtime_host = RuntimeHost(service, external_face=True, external_face_input=True, announce=True,
                                                           desktop_eye_settings=EyeSettings.from_environment(),
                                                           registry_backend=registry_backend, callback_backend=callback_backend,
                                                           output_backend=output_backend, control_backend=control_backend,
                                                           transport_backend=transport_backend)
                                _start_desktop_host(runtime_host, runtime_ports)
                            else:
                                runtime_host = runtime_host_factory(service)
                            master, alive = runtime_host.ports
                            print(f'ViveSR runtime listening on loopback master={master} alive={alive}', file=sys.stderr, flush=True)
                        else:
                            print('Eye tracker is streaming on the shared ViveSR runtime.', file=sys.stderr, flush=True)
                        stream_announced = True
                        if getattr(session,'image_subscription_error',None) == PROTOCOL_UNAUTHORIZED:
                            print('Tracker denied limited eye images (0x20000505). Serving wearable measurements.', file=sys.stderr, flush=True)
                except Exception as setup_error:
                    # The stream is already subscribed. A host-side setup failure
                    # still permits the normal device teardown and acknowledgments.
                    try:
                        stop_streaming()
                    except Exception as shutdown_error:
                        raise RuntimeError(
                            f'{setup_error}. Eye stream shutdown was not confirmed: {shutdown_error}'
                        ) from shutdown_error
                    raise
                if console is not None:
                    console.report();console.poll_input(sys.stdin.fileno())
        except KeyboardInterrupt:
            interrupted = True
        interrupted = interrupted or _stop_requested(args)
        stale = []
        if args.require_fresh_output:
            from .live_readout import publication_is_fresh
            publication = service.runtime.last_publication or {}
            stamps = {'gaze frame': publication.get('publication_complete_monotonic_ns')}
            if not wearable_only and getattr(session,'image_subscription_error',None) != PROTOCOL_UNAUTHORIZED:
                stamps.update((f'eye camera {eye}', service.runtime.last_image_update_ns[eye]) for eye in (0,1))
            now = clock_ns()
            stale = [name for name, stamp in stamps.items() if not publication_is_fresh(stamp, now)]
        if service.state==EyeServiceState.STREAMING:
            stop_streaming()
        elif service.state!=EyeServiceState.CLOSED:
            raise RuntimeError(f'Session ended before streaming ({session.describe_pending_request()}); device state may be uncertain')
        if keepalive is not None:keepalive.check()
        if args.require_fresh_output and interrupted:
            print('Eye trial interrupted.', file=sys.stderr)
            return 2
        if stale:
            print('Stale or missing at the end of capture: ' + ', '.join(stale), file=sys.stderr)
            return 2
        return 0
    except (EyeUsbDisconnected,HidKeepaliveDisconnected,HidDisconnected) as error:
        if service is not None and getattr(service.session, 'frequency_write_unconfirmed', False) is True:
            raise RuntimeError('Tracker disconnected with an unconfirmed advanced frequency write') from error
        if service is not None and getattr(service.session,'startup_calibration_write_pending',False) is True:
            raise RuntimeError('Tracker disconnected during startup calibration; device outcome is unknown') from error
        if args.reconnect and calibration_enabled and service is not None:
            control = service.calibration_control
            if control is not None and control.retire_on_disconnect():
                raise RuntimeError('Device disconnected during calibration: calibration is active or its outcome is unknown') from error
        raise
    finally:
        if trial and service is not None:
            trial.observe_protocol(service.session)
        try:
            try:
                if runtime_host is not None and runtime_host_factory is None:
                    runtime_host.close()
            finally:
                if service is not None:service.close()
                elif link is not None:link.close()
                elif transport is not None:transport.close()
        finally:
            with ExitStack() as cleanup:
                if capture_file is not None:cleanup.callback(capture_file.close)
                if prediction_file is not None:cleanup.callback(prediction_file.close)
                if desktop_power is not None:
                    # Capture a failed startup or late monitor result even if
                    # the diagnostics socket never opened or has closed.
                    if trial:cleanup.callback(trial.observe_hid)
                    cleanup.callback(desktop_power.close)
                elif keepalive is not None:cleanup.callback(keepalive.stop)
                elif hid is not None:cleanup.callback(hid.close)

def main(argv=None):
    # parser() imports EyeRuntime and NumPy; set the policy before that import.
    from .inference_threads import configure_blas_threads
    configure_blas_threads()
    args=parser().parse_args(argv)
    from .eye_trial_progress import EyeTrialProgress, TRIAL_ENV, open_trial_report
    # Interrupting a transfer or publication raises through cleanup guards that
    # close the link immediately. Let that operation finish, then unsubscribe
    # through the existing acknowledged shutdown instead.
    stopped = [False]
    def request_stop(signum, frame):
        stopped[0] = True
    args._stop_requested = lambda: stopped[0]
    with ExitStack() as interrupts:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(signum, request_stop)
            interrupts.callback(signal.signal, signum, previous)
        try:
            if os.environ.get(TRIAL_ENV) != '1':
                return run(args)
            with open_trial_report() as stream:
                trial = args._trial_progress = EyeTrialProgress(stream)
                try:
                    trial.enter('configure_eye_service')
                    return run(args)
                finally:
                    trial.observe_hid()
        except (OSError,RuntimeError,ValueError,TimeoutError) as error:
            print(f'Eye service failed: {error}',file=sys.stderr);return 1

if __name__=='__main__':raise SystemExit(main())
