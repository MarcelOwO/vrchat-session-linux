"""Explicit experimental face-tracking launcher; no device I/O on import."""
import argparse
from contextlib import ExitStack
import errno
import math
import os
import re
import sys
import time
from .inference_threads import configure_blas_threads as _configure_blas_threads

def positive(value):
    try:result=float(value)
    except ValueError as error:raise argparse.ArgumentTypeError('Expected a number') from error
    if not math.isfinite(result) or result<=0:raise argparse.ArgumentTypeError('Expected a positive finite number')
    return result

def version(value):
    if value=='both':return value
    if value in ('1','2'):return int(value)
    raise argparse.ArgumentTypeError('Select 1, 2, or both')

def parser():
    p=argparse.ArgumentParser(description='Run experimental facial tracking on a discovered camera. Hardware behavior is unverified.')
    p.add_argument('--node',default='auto',help='Discovered /dev/videoN camera or auto for a unique preferred capture node (default)')
    p.add_argument('--camera-id',help='Restrict discovery to the camera_id reported by headset_test.py')
    p.add_argument('--device-wait',type=positive,metavar='SECONDS',help='Wait up to this long for the selected facial camera before opening capture')
    p.add_argument('--wait-for-first-camera',action='store_true',help='Keep waiting while the selected camera is absent; --duration still bounds the run')
    p.add_argument('--usb-id',help='Restrict discovery to this USB vendor:product pair')
    p.add_argument('--packing',required=True,choices=('native','swap-halves','query-uvc'),help='Explicit packing or opt-in UVC device query before streaming')
    p.add_argument('--version',type=version,required=True,choices=(1,2,'both'),help='Native lip SDK output version')
    p.add_argument('--timestamp',required=True,choices=('host-monotonic','v4l2-monotonic'),help='Capture-completion or driver-declared monotonic timestamp')
    p.add_argument('--assets',help='Optional root containing model/LPrediction')
    p.add_argument('--preview',action='store_true',help='Include packed camera images in standalone mode (included with --runtime-ports)')
    p.add_argument('--hosted-input',action='store_true',help='Share camera and raw model inputs with the same-user hosted SDK runtime')
    p.add_argument('--capture-backend',choices=('opencv','v4l2'),default='opencv',help='Select experimental camera backend')
    p.add_argument('--configure-facial-sensor',action='store_true',help='Apply the 11 SRanipal sensor settings before enabling the facial stream')
    p.add_argument('--enable-facial-stream',action='store_true',help='Enable the 0bb4:0321 camera stream through its UVC extension and disable it on close')
    p.add_argument('--capture-timeout',type=positive,default=1.,help='V4L2 frame wait timeout in seconds')
    from .runtime_host import add_runtime_port_options
    add_runtime_port_options(p)
    p.add_argument('--diagnostics',action='store_true',help='Enable same-user read-only runtime status socket')
    p.add_argument('--reconnect',action='store_true',help='Retry capture failures at the original USB interface')
    p.add_argument('--reconnect-interval',type=positive,default=1.,help='Seconds between reconnect attempts')
    p.add_argument('--reconnect-attempts',type=int,default=0,help='Maximum retry attempts; 0 means unlimited')
    p.add_argument('--require-fresh-output', action='store_true',
                   help='Exit 2 if the timed trial ends without a fresh SDK publication or is interrupted')
    p.add_argument('--duration',type=positive,help='Optional maximum run time in seconds')
    return p

def run(args,*,discover=None,runtime_factory=None,clock=time.monotonic,sleep=time.sleep):
    from .lip_discovery import discover_facial_cameras,select_facial_camera,select_reconnected_camera,FacialDiscoveryError,FacialCameraChanged,FacialCameraNotFound
    from .lip_runtime import FacialRuntime,FacialRuntimeState,FacialCameraOpenError,TRACKER_TYPES
    from .lip_capture import FacialCaptureError, FacialFrameWaitTimeout
    if args.packing not in ('native','swap-halves','query-uvc') or args.version not in (1,2,'both') or args.timestamp not in ('host-monotonic','v4l2-monotonic'):
        raise ValueError('Invalid capture configuration')
    if args.timestamp=='v4l2-monotonic' and args.capture_backend!='v4l2':
        raise ValueError('V4L2 timestamps require the V4L2 capture backend')
    if args.packing=='query-uvc' and args.capture_backend!='v4l2':raise ValueError('UVC packing query requires V4L2 capture')
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration<=0):raise ValueError('Invalid duration')
    if not math.isfinite(args.reconnect_interval) or args.reconnect_interval<=0 or args.reconnect_attempts<0:
        raise ValueError('Invalid reconnect policy')
    from .runtime_host import RuntimeHost, validate_runtime_ports
    runtime_ports = getattr(args, 'runtime_ports', None)
    validate_runtime_ports(runtime_ports)
    from .runtime_module_registry import runtime_registry_backend
    from .rust_callback_hub import callback_backend as select_callbacks
    from .rust_sdk_outputs import sdk_output_backend
    from .rust_sdk_control import sdk_control_backend
    from .rust_master_transport import sdk_transport_backend
    registry_backend = runtime_registry_backend() if runtime_ports is not None else None
    callback_backend = select_callbacks() if runtime_ports is not None else None
    output_backend = sdk_output_backend() if runtime_ports is not None else None
    control_backend = sdk_control_backend() if runtime_ports is not None else None
    transport_backend = sdk_transport_backend() if runtime_ports is not None else None
    from .facial_discovery_backend import facial_discovery_backend
    facial_discovery_backend()  # Includes read-only selection/probe symbols.
    if args.capture_backend=='v4l2':
        from .v4l2_backend import v4l2_backend
        from .uvc_backend import uvc_backend
        selected=v4l2_backend()  # Fail before discovery/probing if native symbols are absent.
        if uvc_backend()=='rust' and selected!='rust':raise ValueError('Native UVC requires SRANIPAL_LINUX_V4L2=rust')

    def start_host(runtime):
        if runtime_ports is None:
            return None
        predictions = {1: (10,), 2: (15,), "both": (10, 15)}[args.version]
        host = RuntimeHost(runtime, ready_state="running", module_types=(9, *predictions), announce=True,
                           registry_backend=registry_backend, callback_backend=callback_backend,
                           output_backend=output_backend, control_backend=control_backend,
                           transport_backend=transport_backend)
        master, alive = host.start(*runtime_ports)
        try:
            print(f'Facial ViveSR runtime listening on loopback master={master} alive={alive}',
                  file=sys.stderr, flush=True)
        except BaseException:
            host.close()
            raise
        return host

    discover=discover or discover_facial_cameras
    def selected_candidates():
        return tuple(camera for camera in discover()
                     if (args.usb_id is None or camera.usb_id == args.usb_id.lower())
                     and (args.camera_id is None or camera.camera_id == args.camera_id.lower()))

    wait_for_camera = args.wait_for_first_camera
    if wait_for_camera:
        if args.node != 'auto' and not re.fullmatch(r'/dev/video[0-9]+', args.node):
            raise ValueError('Expected auto or a /dev/videoN camera node')
        if args.usb_id is not None and not re.fullmatch(r'[0-9a-fA-F]{4}:[0-9a-fA-F]{4}', args.usb_id):
            raise ValueError('Expected a USB ID in vendor:product hex format')
        if args.camera_id is not None and not re.fullmatch(r'[0-9a-fA-F]{64}', args.camera_id):
            raise ValueError('Expected the camera_id reported by preflight')

    def select_initial_camera(end):
        timeout = args.device_wait
        if timeout is None and not wait_for_camera:
            return select_facial_camera(selected_candidates(), node=args.node)
        if timeout is not None and (isinstance(timeout,bool) or not math.isfinite(timeout) or timeout<=0):
            raise ValueError('Device wait must be positive and finite')
        probe_deadline = clock() + (timeout or 0)
        while end is None or clock() < end:
            cameras = selected_candidates()
            try:
                candidate = select_facial_camera(cameras, node=args.node)
            except FacialCameraNotFound:
                absent = not any(args.node == 'auto' or c.node == args.node for c in cameras)
                delay = .25
                if not (wait_for_camera and absent):
                    delay = min(delay, probe_deadline - clock())
                    if delay <= 0:
                        raise
                if end is not None:
                    delay = min(delay, max(0., end - clock()))
                sleep(delay)
            else:
                return candidate if end is None or clock() < end else None
        return None

    factory=runtime_factory or FacialRuntime.open
    options=dict(swap_halves=args.packing=='swap-halves',assets=args.assets,version=args.version,publish_preview=runtime_ports is not None or args.preview)
    if args.configure_facial_sensor:
        options['configure_facial_sensor'] = True
    if args.enable_facial_stream or args.configure_facial_sensor:
        if args.capture_backend != 'v4l2':
            raise ValueError('Facial stream activation requires V4L2')
        options['enable_facial_stream'] = True
    if args.packing=='query-uvc':options['swap_halves']='query-uvc'
    if args.capture_backend=='v4l2':options.update(capture_backend='v4l2',capture_timeout=args.capture_timeout)
    tracker = output_lease = None
    def open_runtime(selected):
        nonlocal tracker, output_lease
        retained = {} if tracker is None else {'tracker':tracker}
        if output_lease is not None:
            retained['publisher'] = output_lease
        opened = factory(selected, **options, **retained)
        if input_server is not None:
            try:
                # Require a declared capability rather than an incidental
                # attribute synthesized by a custom runtime or test double.
                if not callable(getattr(type(opened),'attach_input_publisher',None)):
                    raise TypeError('Hosted facial input requires an attach_input_publisher runtime method')
                from functools import partial
                generation=input_server.next_generation()
                opened.attach_input_publisher(partial(input_server.publish,generation=generation))
                opened.facial_input_status=input_server.snapshot
            except BaseException:
                opened.close()
                raise
        if isinstance(opened, FacialRuntime):
            # Capture replacement does not destroy the logical prediction
            # module. Keep its model and both numerical histories through gaps.
            tracker = opened.tracker
            if args.reconnect and output_lease is None:
                output_lease = opened.take_output_lease()
        return opened

    def recover(last_error, deadline):
        attempts = 0
        while not args.reconnect_attempts or attempts < args.reconnect_attempts:
            delay = args.reconnect_interval
            if deadline is not None:
                delay = min(delay, deadline - clock())
                if delay <= 0:
                    break
            sleep(delay)
            if deadline is not None and clock() >= deadline:
                break
            attempts += 1
            try:
                selected = select_reconnected_camera(selected_candidates(), candidate)
            except FacialDiscoveryError:
                continue
            try:
                return open_runtime(selected)
            except (FacialCameraOpenError, FacialCameraChanged) as error:
                if isinstance(error.__cause__, PermissionError):
                    raise PermissionError(f'Cannot reopen {selected.node}: {error.__cause__}') from error
                last_error = error
        raise last_error

    host = runtime = input_server = None
    end = clock() + args.duration if wait_for_camera and args.duration is not None else None
    try:
        if wait_for_camera and runtime_factory is None:
            tracker = TRACKER_TYPES[args.version](args.assets)
        candidate = select_initial_camera(end)
        if candidate is None:
            return 2 if args.require_fresh_output else 0
        if getattr(args,'hosted_input',False):
            from .facial_input import FacialInputServer
            # Keep the original source identity and server through camera-node
            # renumbering. Recovery still selects only this physical interface.
            input_server=FacialInputServer(candidate.camera_id)
            input_server.start()
        try:
            runtime = open_runtime(candidate)
        except (FacialCameraOpenError, FacialCameraChanged) as error:
            cause = error.__cause__
            missing = isinstance(cause, OSError) and cause.errno in (errno.ENOENT, errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN)
            if not args.reconnect or not (missing or isinstance(error, FacialCameraChanged)):
                raise
            if end is None and args.duration is not None:
                end = clock() + args.duration
            runtime = recover(error, end)
        if args.diagnostics:runtime.enable_diagnostics()
        host = start_host(runtime)
        if end is None and args.duration is not None:
            end = clock() + args.duration
        while end is None or clock()<end:
            try:
                if args.timestamp=='v4l2-monotonic':runtime.step_device_monotonic()
                else:runtime.step_host_monotonic()
            except (OSError,FacialCaptureError) as error:
                if isinstance(error, FacialFrameWaitTimeout) and runtime.state == FacialRuntimeState.RUNNING:
                    if not args.reconnect or runtime.consecutive_wait_timeouts < 2:
                        continue
                elif not args.reconnect or getattr(runtime,'last_failure_stage',None)!='capture':
                    raise
                if input_server is not None:
                    input_server.retire_generation()
                if output_lease is not None:
                    output_lease.invalidate()
                runtime.close();runtime=None
                runtime = recover(error, end)
                if args.diagnostics:runtime.enable_diagnostics()
                if host is not None:
                    host.replace_service(runtime)
                else:
                    host = start_host(runtime)
        if args.require_fresh_output:
            from .live_readout import publication_is_fresh
            if not publication_is_fresh(runtime.last_frame_monotonic_ns, time.monotonic_ns()):
                print('No fresh facial SDK frame at the end of capture.', file=sys.stderr)
                return 2
        return 0
    except KeyboardInterrupt:
        return 2 if args.require_fresh_output else 0
    finally:
        with ExitStack() as cleanup:
            if output_lease is not None:
                cleanup.callback(output_lease.close)
            if input_server is not None:
                cleanup.callback(input_server.close)
            if runtime is not None:
                cleanup.callback(runtime.close)
            if host is not None:
                cleanup.callback(host.close)
            if output_lease is not None:
                # Retire any partial publication before host shutdown can wait
                # for clients. Keep the reservation until every user has closed.
                output_lease.invalidate()

def main(argv=None):
    args=parser().parse_args(argv)
    _configure_blas_threads()
    try:return run(args)
    except (OSError,RuntimeError,ValueError) as error:
        print(f'Facial service failed: {error}',file=sys.stderr);return 1

if __name__=='__main__':raise SystemExit(main())
