"""Explicit VR overlay calibration client; hardware calibration remains unverified."""
import argparse
import json
import math
import os
import struct
import sys
import time
from pathlib import Path
from .calibration_backend import default_openvr_library, presentation_backend
from .calibration_client import CalibrationClient, CalibrationClientError, CalibrationReadUnavailable
from .calibration_fit import FittingCancelled, guide_fit
from .calibration_sequence import CalibrationSequence,SequenceState
from .openvr_calibration_presenter import OpenVRCalibrationPresenter,OpenVROverlayError
from .tobii_status import PROTOCOL_STATE_ERROR

class CalibrationFailure(RuntimeError):
    def __init__(self, message, sdk_status=None):
        super().__init__(message)
        self.sdk_status = sdk_status

    def exit_status(self, sdk_launch):
        return self.sdk_status if sdk_launch and self.sdk_status is not None else 1


class CalibrationStopFailure(CalibrationFailure):
    def __init__(self, message, sequence, sdk_status=None):
        super().__init__(message, sdk_status)
        reply = sequence.last_result
        self.inactive_stop_request = (
            reply.request_id if sequence.state == SequenceState.FAILED
            and reply.outcome == 'acknowledged' and reply.raw_status == PROTOCOL_STATE_ERROR
            and reply.htc_status == 1026 else None
        )


class CalibrationCancelled(CalibrationFailure):
    """The service confirmed the requested stop."""


class CalibrationDashboardCancelled(CalibrationCancelled):
    """The dashboard cancelled before start or after an acknowledged stop."""


class CalibrationPresentationCancelled(CalibrationCancelled):
    """Presentation failed before start or after an acknowledged cancellation."""


class CalibrationStartupRejected(CalibrationFailure):
    """The tracker rejected lens setup or start before calibration became active."""


def target_feedback(directory):
    """Describe the latest local SDK publication without querying the tracker."""
    from .live_readout import LiveFrameError, read_live_frame
    from .readout import tracking_feedback
    try:
        frame = read_live_frame('eye', directory=directory)
        if frame is None:
            return 'No fresh eye frame available.'
        feedback = tracking_feedback(frame.data.verbose.improvements)
    except (LiveFrameError, OSError, ValueError) as error:
        return f'Eye feedback unavailable: {error}'
    hints = []
    for code, name in dict.fromkeys(zip(feedback['tracking_improvements'],
                                        feedback['tracking_improvement_names'])):
        hints.append(name.removeprefix('TRACKING_IMPROVEMENT_').replace('_', ' ').lower()
                     if name else f'unknown code {code}')
    message = ', '.join(hints) if hints else 'no improvement codes reported'
    return f'Eye frame {frame.data.frame_sequence}: {message}.'


def read_lens_spacing(presenter, output):
    reading = presenter.read_ipd()
    meters = reading.selected_meters()
    from .tobii_commands import lens_vectors_from_ipd
    lens_vectors_from_ipd(meters)
    source = getattr(reading, 'source', 'OpenVR') if reading.system_available and reading.property_error == 0 else 'calibration fallback'
    print(f'Lens IPD: {meters * 1000:.2f} mm ({source})', file=output, flush=True)
    return meters


def run(client,handle,targets,presenter,*,input_fn=input,output=sys.stdout,clock=time.monotonic,sleep=time.sleep,timeout=30.,clear_before_collect=False,frame_directory=None,set_ipd=False,ipd_meters=None,automatic=False):
    if isinstance(timeout,bool) or not isinstance(timeout,(int,float)) or not math.isfinite(timeout) or timeout<=0:
        raise ValueError('Expected a positive finite acknowledgment timeout')
    if type(clear_before_collect) is not bool:raise ValueError('Expected an explicit clear selection')
    sequence=CalibrationSequence(client,handle,targets,presenter,clear_before_collect=clear_before_collect,
                                 advance_on_target_rejection=automatic)
    dashboard_check = getattr(presenter, 'check_dashboard', None) if automatic else None

    def check_dashboard():
        if dashboard_check is not None:
            dashboard_check()

    def check_before_start():
        try:
            check_dashboard()
        except FittingCancelled as error:
            raise CalibrationDashboardCancelled(str(error), 2002) from error
        except (OpenVROverlayError, OSError) as error:
            raise CalibrationPresentationCancelled(
                f'Calibration presentation failed before start: {error}') from error

    def offer_stop(reason, *, can_revisit=False, sdk_status=None):
        if automatic:
            cancel(reason, sdk_status)
        print(reason, file=output, flush=True)
        prompt = 'Type cancel to stop calibration, or Enter to leave the handle active: '
        if can_revisit:
            prompt = 'Type retry to show this target again, cancel to stop, or Enter to leave the handle active: '
        response = input_fn(prompt)
        if can_revisit and response.strip().lower() == 'retry':
            presentation_step(sequence.revisit_rejected_target)
            return
        if response.strip().lower() == 'cancel':
            cancel()
        raise RuntimeError(f'Calibration handle remains active. {reason}')

    def presentation_step(operation):
        try:
            return operation()
        except FittingCancelled:
            cancel('SteamVR dashboard opened', 2002, dashboard=True)
        except Exception as error:
            if sequence.state != SequenceState.PRESENTATION_FAILED:
                raise
            offer_stop(f'Calibration target presentation failed: {error}')

    def wait(*, cancelling=False):
        end = clock() + timeout
        request = sequence.pending_request
        dashboard_cancelled = False
        presentation_error = None
        while True:
            if not cancelling and not dashboard_cancelled and presentation_error is None:
                try:
                    check_dashboard()
                except FittingCancelled:
                    # Resolve the submitted command before deciding whether a stop is needed.
                    dashboard_cancelled = True
                except (OpenVROverlayError, OSError) as error:
                    # Losing the renderer does not resolve the device command.
                    # Keep polling its retained result without showing another
                    # target or submitting an overlapping Stop.
                    presentation_error = error
                    print(f'Calibration presentation failed: {error}. Waiting for '
                          f'request {request} before further commands.', file=output, flush=True)
            try:
                result = presentation_step(lambda: sequence.advance(
                    present_targets=not dashboard_cancelled and presentation_error is None))
            except CalibrationReadUnavailable:
                # The request was already submitted. Its retained result may
                # still be available on the same handle when the socket returns.
                result = None
            if result is not None:
                if result.request_id == request and result.detail:
                    print(result.detail, file=output, flush=True)
                if sequence.result_presentation_error is not None:
                    print(f'Could not hide the calibration target: {sequence.result_presentation_error}', file=output)
                if dashboard_cancelled and sequence.state not in (SequenceState.UNCERTAIN, SequenceState.FAILED):
                    if sequence.state in (SequenceState.LENSES_CONFIGURED, SequenceState.COMPLETE):
                        raise CalibrationDashboardCancelled('Calibration cancelled from the SteamVR dashboard', 2002)
                    cancel('SteamVR dashboard opened', 2002, dashboard=True)
                if presentation_error is not None:
                    reason = f'Calibration presentation failed: {presentation_error}'
                    if sequence.state == SequenceState.LENSES_CONFIGURED:
                        raise CalibrationPresentationCancelled(
                            f'{reason}; calibration was not started') from presentation_error
                    if sequence.state == SequenceState.COMPLETE:
                        # The final Stop has already succeeded. A broken result
                        # display must not turn completed calibration into a
                        # second Stop or an unconfirmed device outcome.
                        print('Calibration Stop acknowledged despite presentation loss.',
                              file=output, flush=True)
                    elif sequence.state not in (SequenceState.UNCERTAIN, SequenceState.FAILED):
                        status = result.htc_status if result.htc_status not in (None, 0) else None
                        if status is not None:
                            reason += f'; calibration command rejected (device {result.raw_status}, SDK {status})'
                        cancel(reason, status, presentation=True)
                return
            remaining = end - clock()
            if remaining <= 0:
                sequence.result_timed_out()
                raise TimeoutError(f'Calibration request {request} timed out; command outcome is unknown')
            sleep(min(.05,remaining))

    def wait_active_command():
        wait()
        if sequence.state in (SequenceState.ACTIVE_COMMAND_REJECTED, SequenceState.TARGET_REJECTED):
            result = sequence.last_result
            offer_stop(f'Calibration command rejected (device {result.raw_status}, SDK {result.htc_status}).',
                       can_revisit=sequence.state == SequenceState.TARGET_REJECTED, sdk_status=result.htc_status)

    def cancel(reason=None, sdk_status=None, *, dashboard=False, presentation=False):
        if reason:
            reason = reason.rstrip('.')
        sequence.cancel()
        wait(cancelling=True)
        if sequence.cancel_presentation_error is not None:
            print(f'Warning: could not hide the calibration target: {sequence.cancel_presentation_error}',file=output)
        if sequence.state==SequenceState.CANCELLED:
            message = f'{reason}. Calibration stopped' if reason else 'Calibration stopped by operator'
            exception = (CalibrationDashboardCancelled if dashboard else
                         CalibrationPresentationCancelled if presentation else CalibrationCancelled)
            raise exception(f'{message}; earlier changes were not rolled back', sdk_status)
        context = f'{reason}. ' if reason else ''
        raise CalibrationStopFailure(f'{context}Cancellation outcome: {sequence.state.value}', sequence)

    def confirm(text, *, show_feedback=False):
        if automatic:
            try:
                check_dashboard()
            except FittingCancelled:
                cancel('SteamVR dashboard opened', 2002, dashboard=True)
            except (OpenVROverlayError, OSError) as error:
                cancel(f'Calibration presentation failed: {error}', presentation=True)
            return
        while True:
            if show_feedback:
                print(target_feedback(frame_directory), file=output, flush=True)
            response=input_fn(text)
            if not show_feedback or response.strip().lower() != 'refresh':
                break
        if response.strip().lower()=='cancel':
            cancel()
        if response.strip():raise RuntimeError('Calibration stopped by operator; inspect the active handle')
    if set_ipd:
        ipd_meters = read_lens_spacing(presenter, output)
    if ipd_meters is not None:
        check_before_start()
        sequence.configure_lenses(ipd_meters)
        wait()
        if sequence.state != SequenceState.LENSES_CONFIGURED:
            result = sequence.last_result
            message = f'Lens configuration {sequence.state.value} (device {result.raw_status}, SDK {result.htc_status})'
            if sequence.state == SequenceState.FAILED and result.outcome in ('rejected','acknowledged') and result.htc_status not in (None,0):
                raise CalibrationStartupRejected(message, result.htc_status)
            raise RuntimeError(message)
    check_before_start()
    sequence.start();wait()
    if sequence.state == SequenceState.FAILED:
        result = sequence.last_result
        if result.outcome in ('rejected','acknowledged') and result.htc_status not in (None,0):
            raise CalibrationStartupRejected(f'Calibration start rejected (device {result.raw_status}, SDK {result.htc_status})',
                                             result.htc_status)
    if sequence.state==SequenceState.READY_TO_CLEAR:
        confirm('Clear the active calibration dataset? Enter to clear, cancel to stop calibration: ')
        presentation_step(sequence.clear_before_collection);wait_active_command()
    while sequence.state==SequenceState.TARGET_READY:
        confirm(f'Look at target {sequence.index+1}/{len(sequence.targets)}; Enter to collect, refresh for feedback, cancel to stop calibration: ', show_feedback=True)
        presentation_step(sequence.confirm_target)
        wait_active_command()
    if sequence.state == SequenceState.TARGETS_INCOMPLETE:
        rejected = ', '.join(f'{index+1} (device {reply.raw_status}, SDK {reply.htc_status})'
                             for index, reply in sequence.rejected_targets)
        # The Unity coroutine latches any failed point but returns the last
        # point's SDK code; an early rejection can therefore finish with code 0.
        cancel(f'Collection rejected at target(s) {rejected}', sequence.last_result.htc_status)
    if sequence.state!=SequenceState.READY_TO_COMPUTE:
        raise RuntimeError(f'Calibration stopped: {sequence.state.value}; inspect the active handle')
    confirm('All targets collected. Enter to compute, cancel to stop calibration: ')
    sequence.compute();wait_active_command()
    if sequence.state!=SequenceState.READY_TO_STOP:
        raise RuntimeError(f'Calibration stopped: {sequence.state.value}; inspect the active handle')
    confirm('Compute acknowledged. Enter to stop, cancel to stop without claiming completion: ')
    sequence.stop();wait()
    if sequence.state!=SequenceState.COMPLETE:
        reply = sequence.last_result
        status = reply.htc_status if sequence.state == SequenceState.FAILED and reply.outcome == 'acknowledged' else None
        raise CalibrationStopFailure(f'Calibration stop outcome: {sequence.state.value}', sequence, status)
    print('Calibration commands acknowledged; tracking accuracy has not been verified.',file=output)
    return sequence

def _finish_calibration(presenter, *, success, show_board, sdk_launch=False):
    if sdk_launch:
        from .calibration_log import report_dashboard_finish
        report_dashboard_finish(success)
    if success:
        from .calibration_log import record_calibration_success
        try:
            record_calibration_success()
        except OSError as error:
            print(f'Calibration succeeded. Could not save calibration history: {error}', file=sys.stderr)
    if show_board:
        try:
            presenter.show_result(success)
        except (OSError, OpenVROverlayError) as error:
            print(f'Calibration result display failed: {error}', file=sys.stderr)


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    # The native SDK passes this private descriptor only to the bundled child.
    if len(argv) == 2 and argv[0] == '--from-sdk' and argv[1].startswith('--sdk-result-fd='):
        fd = int(argv[1].split('=', 1)[1])
        if fd < 3:
            raise ValueError('Invalid SDK calibration result descriptor')
        try:
            os.set_inheritable(fd, False)
            status = _main(['--from-sdk'])
            if os.pwrite(fd, struct.pack('<i', status), 0) != 4:
                raise OSError('Incomplete SDK calibration result write')
            return status & 255
        finally:
            os.close(fd)
    return _main(argv)


def _main(argv):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=('auto', 'openvr', 'openxr'),
                        help='Use native OpenXR on an active Monado runtime, or OpenVR on SteamVR')
    parser.add_argument('--library',help='Path to libopenvr_api.so (required for the OpenVR backend)')
    parser.add_argument('--openxr-helper', type=Path, help='Path to the native OpenXR overlay helper')
    parser.add_argument('--directory',help='Calibration socket directory')
    handle_option=parser.add_mutually_exclusive_group(required=True)
    handle_option.add_argument('--handle',type=int,help='Existing calibration handle')
    handle_option.add_argument('--new-handle',action='store_true',help='Create a handle and release it after completion or an acknowledged cancellation')
    parser.add_argument('--map',type=float,nargs=12,metavar='M',help='Explicit row-major 3x4 HTC-to-HMD coordinate map')
    targets=parser.add_mutually_exclusive_group(required=True)
    targets.add_argument('--target',type=float,nargs=3,action='append',metavar=('X','Y','Z'),help='HTC SDK target in metres; repeat for each point')
    targets.add_argument('--target-profile',choices=('windows-five',),help='Use the supplied Windows calibration program’s five target values')
    parser.add_argument('--width',type=float,help='Overlay width in metres (defaults to the focus mesh diameter for windows-five)')
    parser.add_argument('--frame',choices=('headset','seated','standing'),help='OpenVR tracking origin (required when using the built-in axis conversion)')
    parser.add_argument('--timeout',type=float,default=30.,help='Per-command acknowledgment timeout')
    parser.add_argument('--set-ipd',action=argparse.BooleanOptionalAction,default=None,help='Set lens spacing from OpenVR before starting calibration (default for windows-five)')
    parser.add_argument('--save-local', action='store_true', help='After a successful stop, retrieve and save the current tracker profile')
    parser.add_argument('--clear-before-collect',action=argparse.BooleanOptionalAction,default=None,help='Ask to clear the active device dataset before presenting targets (default for windows-five)')
    parser.add_argument('--automatic',action=argparse.BooleanOptionalAction,default=None,
                        help='Advance the animated windows-five profile on command acknowledgments without terminal input')
    parser.add_argument('--fit-guide', action=argparse.BooleanOptionalAction, default=None,
                        help='Show headset height and IPD guidance before collection (default for an unconfigured SDK launch)')
    parser.add_argument('--fit-timeout', type=float, help='Optional maximum seconds for the complete fitting guide')
    sdk_launch = argv == ['--from-sdk']
    inherited_profile = False
    if sdk_launch or not argv:
        profile = os.environ.get("SRANIPAL_LINUX_CALIBRATION_ARGS")
        if profile is not None:
            inherited_profile = True
            try:
                argv = json.loads(profile)
            except ValueError as error:
                parser.error(f"Invalid calibration arguments: {error}")
            if not isinstance(argv, list) or not all(isinstance(value, str) for value in argv):
                parser.error("Expected a JSON array of calibration arguments")
        elif sdk_launch:
            argv = ['--frame', 'headset', '--target-profile', 'windows-five', '--new-handle']
    args=parser.parse_args(argv)
    try:
        args.backend = presentation_backend(args.backend, library=args.library, helper=args.openxr_helper)
    except ValueError as error:
        parser.error(str(error))
    if sdk_launch and not inherited_profile and args.backend == 'openvr':
        args.library = default_openvr_library()
    if args.backend == 'openvr' and not args.library:
        parser.error('--library is required for the OpenVR backend')
    if args.openxr_helper is not None and args.backend != 'openxr':
        parser.error('--openxr-helper requires --backend openxr')
    if args.backend == 'openxr' and args.frame not in (None, 'headset'):
        parser.error('The OpenXR overlay requires --frame headset')
    automatic = args.automatic
    if automatic is None:
        automatic = sdk_launch and not inherited_profile
    if automatic and not args.target_profile:
        parser.error('--automatic requires --target-profile windows-five')
    fit_guide = args.fit_guide
    if fit_guide is None:
        fit_guide = sdk_launch and not inherited_profile
    if fit_guide and (args.target_profile != 'windows-five' or args.frame not in (None, 'headset')):
        parser.error('--fit-guide requires the headset-relative windows-five profile')
    if args.fit_timeout is not None and (not fit_guide or not math.isfinite(args.fit_timeout) or args.fit_timeout <= 0):
        parser.error('--fit-timeout requires the fitting guide and a positive finite duration')
    if (sdk_launch or inherited_profile) and not automatic and not sys.stdin.isatty():
        parser.error('Manual calibration requires an interactive terminal for target confirmation')
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error('Expected a positive finite acknowledgment timeout')
    from .calibration_targets import UNITY_TO_OPENVR_AXES, WINDOWS_FIVE_TARGETS, WINDOWS_FOCUS_DIAMETER
    if args.map is None:
        if not args.target_profile or args.frame is None:
            parser.error('Supply --map or select --target-profile windows-five and an explicit --frame')
        rows = UNITY_TO_OPENVR_AXES
    else:
        rows = tuple(tuple(args.map[i:i+4]) for i in (0,4,8))
    selected_targets = WINDOWS_FIVE_TARGETS if args.target_profile else args.target
    width = args.width
    if width is None:
        width = WINDOWS_FOCUS_DIAMETER if args.target_profile else .025
    show_board = bool(automatic and args.target_profile == 'windows-five')
    handle=args.handle
    phase = 'Calibration'
    try:
        client=CalibrationClient(directory=args.directory)
        presentation = dict(coordinate_map=rows, width_meters=width, frame=args.frame or 'headset',
                            animate=bool(args.target_profile))
        if args.backend == 'openxr':
            from .openxr_calibration_presenter import OpenXRCalibrationPresenter
            command = [str(args.openxr_helper)] if args.openxr_helper is not None else None
            presentation_context = OpenXRCalibrationPresenter(command=command, **presentation)
        else:
            presentation_context = OpenVRCalibrationPresenter(args.library, **presentation)
        with presentation_context as presenter:
            # Validate the point profile before allocating a control handle.
            CalibrationSequence(client,1,selected_targets,presenter)
            if fit_guide:
                phase = 'Headset fitting'
                if not client.path.is_socket():
                    raise CalibrationClientError(f'Calibration service socket unavailable: {client.path}')
                guide_fit(presenter, args.directory, timeout=args.fit_timeout)
                phase = 'Calibration'
            if show_board:
                presenter.watch_dashboard()
            set_ipd = bool(args.target_profile) if args.set_ipd is None else args.set_ipd
            ipd_meters = read_lens_spacing(presenter, sys.stdout) if set_ipd else None
            if args.new_handle:
                from .calibration_client import CalibrationRejected
                try:
                    handle = client.initial()
                except CalibrationRejected as error:
                    _finish_calibration(presenter, success=False, show_board=show_board, sdk_launch=sdk_launch)
                    print(str(error), file=sys.stderr)
                    return error.status if sdk_launch else 1
                print(f'Calibration handle {handle}',flush=True)
            if show_board:
                try:
                    presenter.begin_running_hint()
                except (OSError, OpenVROverlayError):
                    if args.new_handle:
                        client.release(handle)
                    raise
            try:
                run(client,handle,selected_targets,presenter,timeout=args.timeout,
                    clear_before_collect=(bool(args.target_profile) if args.clear_before_collect is None else args.clear_before_collect),
                    frame_directory=args.directory,
                    ipd_meters=ipd_meters,automatic=automatic)
            except CalibrationFailure as error:
                if args.new_handle and isinstance(error, (CalibrationCancelled, CalibrationStartupRejected)):
                    client.release(handle)
                elif isinstance(error, CalibrationStopFailure):
                    if args.new_handle and error.inactive_stop_request is not None:
                        # The public error alone cannot distinguish an empty device
                        # acknowledgment from a malformed reply with the same status.
                        try:
                            client.release_after_inactive_stop(handle, error.inactive_stop_request)
                        except CalibrationClientError as release_error:
                            print(f'Could not confirm release of handle {handle}: {release_error}', file=sys.stderr)
                        else:
                            print(f'Tracker confirmed calibration inactive. Released handle {handle}.', flush=True)
                    else:
                        print(f'Check calibration handle {handle} before further commands.', file=sys.stderr)
                if error.sdk_status is not None and not isinstance(error, CalibrationDashboardCancelled):
                    _finish_calibration(presenter, success=False, show_board=show_board, sdk_launch=sdk_launch)
                print(str(error), file=sys.stderr)
                return error.exit_status(sdk_launch)
            # At this point compute and stop have both succeeded. Optional Linux
            # archive/export or lease cleanup can fail separately from calibration.
            try:
                if args.save_local:
                    phase = 'Calibration completed. Profile snapshot'
                    request = client.save_local(handle)
                    end = time.monotonic() + args.timeout
                    while (result := client.inspect_result(handle)) is None:
                        remaining = end - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError('Profile snapshot completion is unknown')
                        time.sleep(min(.05, remaining))
                    if result.request_id != request or result.outcome != 'acknowledged' or result.raw_status != 0:
                        if args.new_handle and result.request_id == request and result.outcome in ('rejected', 'acknowledged'):
                            client.release(handle)
                        message = f'Profile snapshot unconfirmed (request {result.request_id}, {result.outcome}, device {result.raw_status})'
                        if result.request_id == request and result.detail:
                            message += f'. {result.detail}'
                        raise RuntimeError(message)
                    print('Current tracker profile saved.', flush=True)
                if args.new_handle:
                    phase = 'Calibration completed. Handle release'
                    client.release(handle)
            finally:
                _finish_calibration(presenter, success=True, show_board=show_board, sdk_launch=sdk_launch)
        return 0
    except FittingCancelled as error:
        print(str(error), file=sys.stderr, flush=True)
        return 2002 if sdk_launch else 1
    except (ValueError,RuntimeError,OSError,TimeoutError,EOFError,KeyboardInterrupt,CalibrationClientError,OpenVROverlayError) as error:
        identity=f'handle {handle}' if handle is not None else 'the calibration service'
        print(f'{phase} did not complete: {error}. Check {identity} before further commands.',file=sys.stderr)
        if sdk_launch and isinstance(error, CalibrationFailure):
            return error.exit_status(sdk_launch)
        return 1

if __name__=='__main__':raise SystemExit(main())
