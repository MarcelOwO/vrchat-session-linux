#!/usr/bin/env python3
"""Inventory tracking devices, or run one bounded first capture through the Linux service."""
import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack

from sranipal_linux.eyelid_validation import (
    CLOSED_THRESHOLD, OPEN_THRESHOLD, EyeExpressionObservation, EyeWinkObservation, EyelidTrial,
    SampleRange, observe_running_eyelids, valid_openness,
)
from sranipal_linux.eye_diagnostics import read_status
from sranipal_linux.eye_trial_progress import TRIAL_ENV, read_trial_report
from sranipal_linux.eye_discovery import (discover_eye_hid, discover_eye_status_hid, discover_eye_usb,
                                          select_eye_hid, select_eye_usb)
from sranipal_linux.hid_control import LinuxHid, observe
from sranipal_linux.lip_discovery import FacialCameraNotFound, discover_facial_cameras, select_facial_camera
from sranipal_linux.live_readout import PublicationRate, read_live_frame
from sranipal_linux.readout import tracking_feedback
from sranipal_linux.pupil_validation import PupilObservation
from sranipal_linux.probe import tracking_usb_devices
from sranipal_linux.lip_shapes import LipShapeV2
from pathlib import Path


def accessible(node):
    return os.access(node, os.R_OK | os.W_OK)


def service_command(kind, eyes, cameras, *, wake_hid=None, lip_packing='native', duration=15, require_fresh=True,
                    rust_facial=False, desktop_eye_power=False):
    if rust_facial and kind != 'lip':
        raise ValueError('Rust facial capture requires a lip trial')
    if kind == 'eye':
        options = ['eye_service_cli', '--device', 'auto', '--channel', 'auto',
                   '--info-method', 'query', '--clock-method', 'auto',
                   '--response-profile', 'platform-service', '--subscription-fields', 'service-empty',
                   '--allow-partial-measurements', '--sync-interval', '2', '--diagnostics']
        if desktop_eye_power:
            # The service waits for the HTC control interface and verifies it
            # before looking for the Tobii USB device, which can still be asleep.
            node = None
            options.extend(('--wake-on-discovery', '--device-wait', '10', '--desktop-eye-power',
                            '--runtime-ports', '0', '0', '--startup-calibration', 'off'))
        elif wake_hid is None:
            eye = select_eye_usb(eyes)
            node = eye.device_node
            options.extend(('--device-sysfs', eye.sysfs_name))
        else:
            node = wake_hid.node
            options.extend(('--hid-node', 'auto', '--hid-sysfs', wake_hid.usb_topology,
                            '--hid-request-status', '--device-wait', '8'))
            if eyes:
                options.extend(('--device-sysfs', select_eye_usb(eyes).sysfs_name))
    else:
        # Limit unattended selection to the facial accessory's USB identity.
        # The broader service also accepts cameras matched only by product name.
        candidates = [camera for camera in cameras if camera.usb_id == '0bb4:0321']
        try:
            camera = select_facial_camera(candidates, node='auto', require_confirmed_format=True)
        except FacialCameraNotFound as error:
            if candidates and all(not os.path.exists(c.node) for c in candidates):
                nodes = ', '.join(c.node for c in candidates)
                raise FacialCameraNotFound(
                    f'Facial tracker found in sysfs, but its video nodes are unavailable here: {nodes}'
                ) from error
            raise
        node = camera.node
        options = ['lip_service_cli', '--node', 'auto', '--usb-id', '0bb4:0321', '--camera-id', camera.camera_id, '--capture-backend', 'v4l2',
                   '--packing', lip_packing, '--version', 'both', '--timestamp', 'host-monotonic', '--diagnostics']
    if node is not None and not accessible(node):
        if not os.path.exists(node):
            raise FileNotFoundError(f'Device found in sysfs, but its node is unavailable here: {node}')
        raise PermissionError(f'The current user needs read and write access to {node}')
    if rust_facial:
        from rust_facial_trial import EXECUTABLE
        from sranipal_linux.model_assets import asset_root
        command = [str(EXECUTABLE), '--live', '--assets', str(asset_root()),
                   '--usb-id', camera.usb_id, '--camera-id', camera.camera_id,
                   '--packing', lip_packing, '--version', 'both', '--timestamp', 'host', '--duration', str(duration)]
    else:
        module, *args = options
        command = [sys.executable, '-m', 'sranipal_linux.' + module, *args, '--duration', str(duration)]
    if require_fresh:
        command.append('--require-fresh-output')
    return command


def fixation_trial(command, library, *, backend='openvr', report=None):
    from sranipal_linux.gaze_validation import fixation_presenter, measure_fixations
    if report is None:
        report = {}
    report.update(presentation_backend=backend, targets=[], trial_complete=False)
    with fixation_presenter(library, backend=backend) as presenter, tempfile.TemporaryDirectory(prefix='sranipal-fixation-') as directory:
        env = dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory)
        with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, start_new_session=True) as producer:
            def read():
                if producer.poll() is not None:
                    raise RuntimeError(f'Eye service exited before fixation measurement finished (status {producer.returncode})')
                return read_live_frame('eye', directory=directory)

            try:
                deadline = time.monotonic() + 20
                while read() is None:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Eye service produced no fresh frame within 20 seconds')
                    time.sleep(.02)
                measure_fixations(presenter, read, seconds=2., settle_seconds=2., report=report)
            finally:
                if producer.poll() is None:
                    producer.send_signal(signal.SIGINT)
                try:
                    producer.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    producer.kill()
                    producer.wait()
                    raise TimeoutError('Eye service did not confirm stream shutdown')
            if producer.returncode:
                raise RuntimeError(f'Eye service shutdown returned {producer.returncode}')
    report['trial_complete'] = True
    return report


class BinocularGazeCoverage:
    """Count simultaneous valid gaze directions by reported eyelid state."""
    def __init__(self):
        self.counts = {state: [0, 0] for state in
                       ('both_open', 'at_least_one_closed', 'intermediate', 'openness_unavailable')}

    def observe(self, left, right):
        if not (valid_openness(left) and valid_openness(right)):
            state = 'openness_unavailable'
        elif min(left.openness, right.openness) >= OPEN_THRESHOLD:
            state = 'both_open'
        elif min(left.openness, right.openness) <= CLOSED_THRESHOLD:
            state = 'at_least_one_closed'
        else:
            state = 'intermediate'
        counts = self.counts[state]
        counts[0] += 1
        if left.validity & right.validity & 2:
            counts[1] += 1

    def report(self):
        groups = {'all': [sum(n) for n in zip(*self.counts.values())], **self.counts}
        return {state: {'sampled_frames': total, 'binocular_gaze_valid_frames': valid,
                        'valid_fraction': valid / total if total else None}
                for state, (total, valid) in groups.items()}


def compare_lip_packing(previews, *, preview_packing='native'):
    import numpy as np
    from sranipal_linux.lip_camera import pack_camera_frame
    from sranipal_linux.lip_tracker import LipTracker
    from sranipal_linux.lip_postprocess import PRESENCE_THRESHOLD
    tracker = LipTracker()
    result = {}
    # SDK previews already carry the selected half order.
    if preview_packing == 'native':
        names = ('native','swapped')
    elif preview_packing == 'swap-halves':
        names = ('swapped','native')
    else:
        names = ('as_published','opposite')
    for swap, name in zip((False, True), names):
        scores = []
        for pixels in previews:
            image = np.frombuffer(pixels, dtype=np.uint8).reshape(400,800)
            score = tracker.predict_image(pack_camera_frame(image, swap_halves=swap))[0]
            scores.append(float(score))
        result[name] = {'samples':len(scores), 'presence_min':min(scores,default=None),
                        'presence_max':max(scores,default=None),
                        'at_or_above_threshold':sum(score >= PRESENCE_THRESHOLD for score in scores)}
    return result


def capture(kind, command, *, check_blinks=False, check_half_open=False, check_winks=None, compare_packing=False,
            gaze_only=False, module_trial=None, duration=15, rust_facial=False, rust_eye_prediction=False,
            desktop_eye_power=False):
    previews = []
    next_preview = 0.
    last = None
    sequences = set()
    movement = SampleRange()
    jaw_open = SampleRange()
    legacy_weights = SampleRange()
    legacy_sequences = set()
    gaze = {side: SampleRange() for side in ("left","right")}
    coverage = BinocularGazeCoverage()
    pupils = {side: PupilObservation() for side in gaze}
    eyelids = EyelidTrial()
    image_sources = [set(), set()]
    image_publications = image_updates = pixel_changes = None
    feedback_counts = {}
    next_snapshot = 0.
    facial_diagnostics = dict.fromkeys(('effective_packing', 'stream_start_exchange', 'dual_presence_samples', 'dual_presence_above_threshold',
                                       'dual_expression_gate_frames', 'pixel_changes', 'frame_wait_timeouts', 'consecutive_wait_timeouts', 'damaged_frames', 'short_frames', 'missing_driver_frames',
                                       'superseded_frames', 'driver_frame_age_ms', 'driver_sequence_discontinuities', 'mean_tracker_processing_ms',
                                       'capture_to_output_samples', 'mean_capture_to_output_ms', 'captures_over_frame_interval'))
    publication_rate = PublicationRate()
    reported_rate = None
    clock_synchronized = None
    usb_device_info = None
    last_hid_snapshot = None
    streaming_power = None
    trial_timed_out = False
    usb_input_queue = None
    clock_method = None
    clock_offset_us = None
    rejected_sync_samples = None
    eye_events = dict.fromkeys(('clock_backend', 'discovery_backend', 'native_usb_clock_sample',
                                'streaming_wearable_events', 'streaming_image_events',
                                'prediction_diagnostics', 'prediction_backend', 'inference_cache',
                                'image_pipeline_frames', 'mean_image_pipeline_ms', 'last_image_pipeline_ms',
                                'unsynchronized_measurements', 'clock_age_dropped_measurements',
                                'last_decoded_wearable_field_ids', 'rejected_wearable_samples', 'last_wearable_decode_error',
                                'rejected_image_events', 'last_image_decode_error'))
    with tempfile.TemporaryDirectory(prefix='sranipal-test-') as directory, ExitStack() as resources:
        env = dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory)
        native = None
        if rust_facial:
            from rust_facial_trial import RustFacialTrial, diagnostics
            native = RustFacialTrial(resources, directory)
        if kind == 'eye':
            env[TRIAL_ENV] = '1'
        with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, start_new_session=True,
                              stdout=native.log if native is not None else None) as process:
            deadline = time.monotonic() + duration + 15
            try:
                while process.poll() is None:
                    if time.monotonic() >= deadline:
                        if kind != 'eye':
                            raise TimeoutError('Service exceeded the first-test deadline')
                        trial_timed_out = True
                        break
                    sample_preview = compare_packing and len(previews) < 30 and time.monotonic() >= next_preview
                    frame = read_live_frame(kind, directory=directory, include_auxiliary=sample_preview,
                                            skip_identity=last if kind != 'eye' else None)
                    if kind == 'eye' and frame is None:
                        if eyelids.available and module_trial is not None:
                            module_trial.observe(None)
                        eyelids.observe(None)
                        last = None
                    if frame is not None and frame.identity != last:
                        last = frame.identity
                        data = frame.data
                        if module_trial is not None and module_trial.error is None:
                            module_trial.observe(frame)
                        if kind == 'eye':
                            eyelids.observe(frame)
                            sequences.add(data.frame_sequence)
                            coverage.observe(data.verbose.left, data.verbose.right)
                            feedback = tracking_feedback(data.verbose.improvements)
                            codes = zip(feedback['tracking_improvements'],feedback['tracking_improvement_names'])
                            for key in set(codes):
                                feedback_counts[key] = feedback_counts.get(key,0) + 1
                            directions = []
                            for side, stats in gaze.items():
                                eye = getattr(data.verbose, side)
                                pupils[side].observe(eye)
                                if eye.validity & 2:
                                    xyz = [eye.direction.x, eye.direction.y, eye.direction.z]
                                    stats.add(xyz)
                                    directions.extend(xyz)
                            if len(directions)==6:
                                movement.add(directions)
                        else:
                            if native is not None:
                                publication_rate.observe(data.frame, frame.published_monotonic_ns)
                            if sample_preview and frame.auxiliary is not None:
                                previews.append(frame.auxiliary)
                                next_preview = time.monotonic() + .5
                            sequences.add(data.frame)
                            movement.add(list(data.weights[:37]))
                            jaw_open.add([data.weights[LipShapeV2.JawOpen]])
                            legacy = read_live_frame('lip-v1', directory=directory)
                            if legacy is not None and (legacy.data.frame, legacy.data.time) == (data.frame, data.time):
                                legacy_weights.add(list(legacy.data.weights))
                                legacy_sequences.add(data.frame)
                    if module_trial is not None and module_trial.error is None:
                        try:
                            # The standalone Rust trial serves the SDK directly from fresh frames.
                            ready = native is not None or (Path(directory)/(kind+'.ports')).exists()
                            if module_trial.child is None and sequences and ready:
                                module_trial.start(directory)
                            if module_trial.child is not None:
                                module_trial.poll()
                        except (OSError, ValueError, RuntimeError) as error:
                            module_trial.error = str(error)
                    if native is None and time.monotonic() >= next_snapshot:
                        next_snapshot = time.monotonic() + .2
                        try:
                            status = read_status(directory=directory, timeout=.2, module='eye' if kind=='eye' else 'face')
                        except (FileNotFoundError, ConnectionError, TimeoutError):
                            # Startup and shutdown can overlap the observation.
                            pass
                        else:
                            publication = status.get('last_publication') or {}
                            if kind == 'eye':
                                if status.get('hid_keepalive') is not None:
                                    last_hid_snapshot = status['hid_keepalive']
                                usb_device_info = status.get('usb_device_info')
                                if status.get('usb_input_queue') is not None:
                                    usb_input_queue = status['usb_input_queue']
                                clock_method = status.get('clock_method')
                                stamp = publication.get('publication_complete_monotonic_ns')
                                rate = status.get('notified_output_frequency')
                                image_publications = status.get('image_publications')
                                image_updates = status.get('image_updates_by_eye')
                                pixel_changes = status.get('pixel_changes_by_eye')
                            else:
                                stamp = status.get('last_frame_monotonic_ns')
                                rate = status.get('camera_reported_fps')
                                facial_diagnostics.update((key, status.get(key)) for key in facial_diagnostics)
                            publication_rate.observe(status.get('frames_published'), stamp)
                            if rate is not None:
                                reported_rate = rate
                            if kind == 'eye' and status.get('service_state') == 'streaming':
                                if desktop_eye_power and status.get('hid_keepalive'):
                                    streaming_power = status['hid_keepalive'].get('power_results_by_phase')
                                clock_synchronized = status['clock_synchronized']
                                clock_offset_us = status.get('clock_offset_us')
                                rejected_sync_samples = status['rejected_sync_samples']
                                eye_events.update((key, status.get(key)) for key in eye_events)
                            for image in publication.get('images', []):
                                image_sources[image['eye_id']].add((image['source_frame'], image['source_timestamp']))
                    time.sleep(.005)
            finally:
                try:
                    if module_trial is not None:
                        module_trial.close()
                finally:
                    if process.poll() is None:
                        process.send_signal(signal.SIGINT)
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
        if native is not None:
            sdk_observation, native_summary = native.report()
            facial_diagnostics.update(diagnostics(native_summary))
            reported_rate = native_summary.get('metrics', {}).get('camera_reported_fps')
        if kind == 'eye':
            trial_progress = read_trial_report(directory)
            if last_hid_snapshot is not None:
                # An early snapshot can outlive the child on a forced exit.
                if trial_progress is None:
                    trial_progress = {}
                stored_reports = (trial_progress.get('hid') or {}).get('valid_status_reports', -1)
                # A failed exchange can complete without another status report.
                stored_exchanges = (trial_progress.get('hid') or {}).get('power_exchanges', -1)
                if (last_hid_snapshot['valid_status_reports'] > stored_reports or
                        last_hid_snapshot.get('power_exchanges', -1) > stored_exchanges):
                    trial_progress['hid'] = last_hid_snapshot
    span = movement.span()
    observed = process.returncode == 0 and len(sequences) >= 2 and movement.count >= 2 and span > .01
    result = {'kind':kind, 'service_exit':process.returncode, 'distinct_sequences':len(sequences),
            'usable_samples':movement.count, 'max_component_span':span, 'movement_observed':observed}
    result['publication_rate_hz'] = publication_rate.hz()
    result['device_reported_rate_hz'] = reported_rate
    passed = observed
    if kind == 'eye':
        result['startup'] = trial_progress
        result['trial_deadline_exceeded'] = trial_timed_out
        result['gaze_by_eye'] = {side:{'valid_samples':stats.count,'max_component_span':stats.span()}
                                 for side,stats in gaze.items()}
        result['pupils_by_eye'] = {side: item.report() for side, item in pupils.items()}
        result['binocular_gaze_coverage'] = coverage.report()
        expressions = eyelids.expressions
        result['expressions_by_eye'] = {side: item.report() for side, item in expressions.items()}
        if gaze_only:
            for eye_report in result['expressions_by_eye'].values():
                eye_report['expression_spans'] = None
        result['sampled_tracking_improvements'] = [
            {'code':code, 'name':name, 'sampled_frames':count}
            for (code,name),count in sorted(feedback_counts.items())]
        counts = [len(sources) for sources in image_sources]
        result['usb_device_info'] = usb_device_info
        result['usb_input_queue'] = usb_input_queue
        result['clock_method'] = clock_method
        result['clock_offset_us_at_last_streaming_snapshot'] = clock_offset_us
        result['clock_synchronized_at_last_streaming_snapshot'] = clock_synchronized
        result['rejected_clock_samples_at_last_streaming_snapshot'] = rejected_sync_samples
        result.update(eye_events)
        result['distinct_sampled_images_per_eye'] = counts
        result['image_publications'] = image_publications
        result['image_updates_by_eye'] = image_updates
        result['pixel_changes_by_eye'] = pixel_changes
        updates = counts if image_updates is None else image_updates
        binocular = not trial_timed_out and observed and all(stats.span() > .01 for stats in gaze.values())
        result['eye_trial_scope'] = 'wearable-only' if gaze_only else 'gaze-and-images'
        result['binocular_gaze_passed'] = binocular
        result['stereo_images_passed'] = (None if gaze_only else
                                           min(updates) >= 2 and pixel_changes is not None and min(pixel_changes) >= 1)
        passed = binocular and (gaze_only or result['stereo_images_passed'])
        if desktop_eye_power:
            outcomes = ((trial_progress or {}).get('hid') or {}).get('power_results_by_phase') or {}
            phase_passed = {}
            for phase in ('startup', 'discovery', 'periodic'):
                outcome = outcomes.get(phase) or {}
                successes = outcome.get('successes', 0)
                phase_passed[phase] = (successes > 0 and outcome.get('last_result') == 0 and
                                       (phase == 'discovery' or successes == outcome.get('attempts')))
            periodic_observed = ((streaming_power or {}).get('periodic') or {}).get('successes', 0) > 0
            wearable_events = eye_events['streaming_wearable_events']
            power_passed = (all(phase_passed.values()) and periodic_observed and binocular and
                            (wearable_events or 0) >= 2)
            result['desktop_eye_power'] = dict(
                outcomes=outcomes, phase_passed=phase_passed, periodic_success_observed_while_streaming=periodic_observed,
                streaming_wearable_events=wearable_events, binocular_gaze_passed=binocular, passed=power_passed)
            passed = passed and power_passed
        if rust_eye_prediction:
            result['rust_prediction_verified'] = eye_events['prediction_backend'] == 'rust' and bool(
                eye_events['image_pipeline_frames'])
            passed = passed and result['rust_prediction_verified']
        if check_blinks:
            result['blink_check_passed'] = all(item.cycles > 0 for item in expressions.values())
            passed = passed and result['blink_check_passed']
        if check_half_open:
            result['longest_binocular_intermediate_ms'] = eyelids.binocular_hold_ns / 1e6
            result['half_open_check_passed'] = (not gaze_only and eyelids.source != 'wearable-only'
                                                and eyelids.half_open_passed())
            passed = passed and result['half_open_check_passed']
        if check_winks:
            requested = ('left', 'right') if check_winks == 'both' else (check_winks,)
            result['wink_target'] = check_winks
            result['winks_by_eye'] = {side: item.report() for side, item in eyelids.winks.items()}
            result['wink_check_passed'] = eyelids.wink_passed(check_winks)
            passed = passed and result['wink_check_passed']
    else:
        if compare_packing:
            result['packing_comparison'] = compare_lip_packing(previews, preview_packing=facial_diagnostics['effective_packing'])
        result['sdk_jaw_open_span'] = jaw_open.span()
        result['matched_legacy_sequences'] = len(legacy_sequences)
        result['legacy_weight_span'] = legacy_weights.span()
        # During sustained absence the legacy predictor returns the presence
        # score in slot 26. Count motion on independently identifiable weights.
        result['legacy_expression_span'] = legacy_weights.span(stop=26)
        result.update(facial_diagnostics)
        changes = facial_diagnostics['pixel_changes']
        passed = (observed and jaw_open.span() > .01 and changes is not None and changes > 0
                  and len(legacy_sequences) >= 2 and result['legacy_expression_span'] > .01)
        if rust_facial:
            result.update(producer='rust', input_mode=native_summary.get('mode'), sdk_getters=sdk_observation,
                          fresh_output_at_end=native_summary.get('fresh_output_at_end'),
                          interrupted=native_summary.get('interrupted'), producer_error=native_summary.get('error'),
                          cleanup_error=native_summary.get('cleanup_error'))
            passed = (passed and result['fresh_output_at_end'] is True and result['interrupted'] is False
                      and result['producer_error'] is None and result['cleanup_error'] is None
                      and sdk_observation['matched_sequences'] >= 2 and sdk_observation['legacy_expression_span'] > .01
                      and sdk_observation['jaw_open_span'] > .01)
    if module_trial is not None:
        result['vrcft_module'] = module_trial.report()
        if kind == 'eye' and check_half_open:
            hold = result['vrcft_module'].get('matched_bilateral_half_open', {})
            result['vrcft_half_open_passed'] = hold.get('passed', False)
            passed = passed and result['vrcft_half_open_passed']
        if kind == 'eye' and check_winks:
            matches = result['vrcft_module'].get('matched_wink_updates', {})
            result['vrcft_wink_passed'] = all(matches.get(side, 0) > 0 for side in requested)
            passed = passed and result['vrcft_wink_passed']
        passed = passed and result['vrcft_module']['passed']
    result['capture_passed'] = passed
    return result


def offline_rehearsal(*, rust_eye_prediction=False):
    import numpy as np
    from sranipal_linux.eye_measurements import WearableVerboseSample
    from sranipal_linux.eye_pipeline import EyePipeline
    from sranipal_linux.frames import Verbose, publish
    from sranipal_linux.lip_tracker import LipTrackerDual

    lips = LipTrackerDual()
    measurement = WearableVerboseSample(0, bytes(Verbose()))
    checked = {}
    with tempfile.TemporaryDirectory(prefix='sranipal-rehearsal-') as directory:
        eye_image = np.arange(20000, dtype=np.uint8).reshape(100, 200)
        auxiliary = None
        if rust_eye_prediction:
            from sranipal_linux.rust_eye_predictor import RustEyePredictor
            with RustEyePredictor() as predictor:
                prediction = predictor.predict(eye_image, measurement, frame_sequence=1, timestamp_ms=0)
                eye, auxiliary = prediction.frame, prediction.auxiliary
        else:
            eye = EyePipeline().process(eye_image, measurement, frame_sequence=1, timestamp_ms=0)
        lip_image = np.arange(320000, dtype=np.uint8).reshape(400, 800)
        legacy, modern = lips.process_camera_image(lip_image, swap_halves=False, frame_sequence=1, timestamp_ms=0)
        for kind, frame in (('eye', eye), ('lip-v1', legacy), ('lip', modern)):
            expected_aux = auxiliary if kind == 'eye' else None
            publish(frame, directory=directory, eye_aux=expected_aux)
            sample = read_live_frame(kind, directory=directory, include_auxiliary=expected_aux is not None)
            if sample is None or bytes(sample.data) != bytes(frame) or sample.auxiliary != expected_aux:
                raise RuntimeError(f'{kind} SDK frame readback failed')
            checked[kind] = 'model ran and SDK frame matched'
    return {'mode': 'synthetic', 'eye_prediction_backend': 'rust' if rust_eye_prediction else 'python',
            'frames': checked}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--observe-eyelids', action='store_true',
                      help='Check a held half closure and blinks using the running tracker output')
    mode.add_argument('--offline', action='store_true', help='Run both models and verify SDK frame readback with synthetic inputs')
    mode.add_argument('--preflight', action='store_true',
                      help='Rehearse both models and check both capture targets without starting streams')
    mode.add_argument('--run', choices=('hid','eye','lip','both','fixation'), help='Observe HTC HID, run a tracking trial, or measure gaze at five visible VR fixation targets.')
    parser.add_argument('--duration', type=int, metavar='SECONDS', help='Observation or capture time (default 15 seconds)')
    parser.add_argument('--eye-keepalive', action='store_true', help='Answer HTC status during the six-second HID diagnostic or throughout an eye capture')
    parser.add_argument('--desktop-eye-power', action='store_true',
                        help='Test the hosted desktop startup, discovery and periodic eye-power exchanges and wearable gaze')
    parser.add_argument('--request-eye-status', action='store_true', help='Send one HTC status request during the two-second HID observation')
    parser.add_argument('--lip-packing', choices=('native','swap-halves','query-uvc'),
                        help='Use this facial image order. Sensor configuration trials default to querying the camera.')
    parser.add_argument('--compare-lip-packing',action='store_true',help='After a lip trial, compare face-presence scores on the same camera frames in both half orders')
    parser.add_argument('--rust-facial', action='store_true',
                        help='Test the native Rust facial producer and both native SDK getters with --run lip')
    parser.add_argument('--configure-facial-sensor', action='store_true', help='Apply the SRanipal facial sensor settings and enable the stream for this lip trial')
    parser.add_argument('--enable-facial-stream', action='store_true', help='Send the facial tracker stream-enable and cleanup commands during a lip trial')
    parser.add_argument('--check-blinks', action='store_true', help='Require an open-close-open cycle from each eye during the gaze trial')
    parser.add_argument('--check-half-open', action='store_true', help='Require each eye to hold intermediate openness for 0.5 seconds and complete a blink; needs eye images')
    parser.add_argument('--check-winks', nargs='?', const='both', choices=('both', 'left', 'right'),
                        help='Require a 0.5-second wink with the other eye open; default both sides, or wink only the named eye to check side identity')
    parser.add_argument('--check-vrcft', action='store_true', help='Compare eye or lip SDK frames with VRCFaceTracking 6.0 unified updates on loopback')
    parser.add_argument('--vrcft-dir', type=Path, help='VRCFaceTracking application directory for --check-vrcft')
    parser.add_argument('--vrcft-module', type=Path, help='Rebuilt SRanipal module DLL for --check-vrcft')
    parser.add_argument('--gaze-only', action='store_true', help='Test wearable gaze and any valid tracker-reported eye openness without requesting eye images')
    parser.add_argument('--rust-eye-prediction', action='store_true',
                        help='Use the Rust camera-based eyelid predictor with --offline or --run eye')
    parser.add_argument('--record-clock-offsets', action='store_true', help='Include per-event SDK clock offsets in the recording')
    parser.add_argument('--record-eye-events', metavar='PATH', help='Save processed eye images and gaze events for offline replay')
    parser.add_argument('--record-eye-predictions', metavar='PATH', help='Save raw eye model outputs, validity and filter state as private JSONL')
    args = parser.parse_args(argv)
    if args.desktop_eye_power:
        if args.run != 'eye' or args.eye_keepalive:
            parser.error('--desktop-eye-power requires --run eye and its own HID reader; omit --eye-keepalive')
        if not (args.check_half_open or args.rust_eye_prediction or args.record_eye_predictions):
            args.gaze_only = True
    if args.rust_facial and args.run != 'lip':
        parser.error('--rust-facial requires --run lip')
    if args.rust_eye_prediction and (args.gaze_only or (not args.offline and args.run != 'eye')):
        parser.error('--rust-eye-prediction requires --offline or --run eye with camera images')
    if args.duration is not None and (not (args.observe_eyelids or args.run in ('eye', 'lip', 'both')) or args.duration <= 0):
        parser.error('--duration requires a positive time and --observe-eyelids or --run eye, lip or both')
    duration = args.duration if args.duration is not None else 15
    if args.check_vrcft and args.run not in ('lip','both','eye'):
        parser.error('--check-vrcft requires --run eye, lip or both')
    if (args.vrcft_dir or args.vrcft_module) and not (args.check_vrcft or args.run == 'both'):
        parser.error('VRCFaceTracking paths require --check-vrcft')
    if args.eye_keepalive and args.run not in ('hid','eye','both','fixation'):
        parser.error('--eye-keepalive requires --run hid, eye, both or fixation')
    if args.request_eye_status and args.run != 'hid':
        parser.error('--request-eye-status requires --run hid')
    if args.lip_packing and args.run not in ('lip','both'):
        parser.error('--lip-packing requires --run lip or both')
    if args.compare_lip_packing and args.run != 'lip':
        parser.error('--compare-lip-packing requires --run lip')
    if args.configure_facial_sensor and args.run not in ('lip','both'):
        parser.error('--configure-facial-sensor requires --run lip or both')
    if args.enable_facial_stream and args.run not in ('lip','both'):
        parser.error('--enable-facial-stream requires --run lip or both')
    if args.check_blinks and args.run != 'eye':
        parser.error('--check-blinks requires --run eye')
    if args.check_half_open and (args.run != 'eye' or args.gaze_only):
        parser.error('--check-half-open requires --run eye without --gaze-only')
    if args.check_winks and not (args.observe_eyelids or args.run == 'eye'):
        parser.error('--check-winks requires --observe-eyelids or --run eye')
    if args.gaze_only and args.run not in ('eye','both'):
        parser.error('--gaze-only requires --run eye or both')
    if args.record_clock_offsets and not args.record_eye_events:
        parser.error('--record-clock-offsets requires --record-eye-events')
    if args.record_eye_events and args.run != 'eye':
        parser.error('--record-eye-events requires --run eye')
    if args.record_eye_predictions and (args.run != 'eye' or args.gaze_only):
        parser.error('--record-eye-predictions requires --run eye without --gaze-only')
    if args.observe_eyelids:
        try:
            result = observe_running_eyelids(duration, args.check_winks)
        except (OSError, RuntimeError, ValueError) as error:
            print(f'Eyelid observation failed: {error}', file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2))
        return 0 if result['capture_passed'] else 2
    with ExitStack() as resources:
        if args.rust_facial or args.desktop_eye_power or (args.rust_eye_prediction and not args.offline):
            from sranipal_linux.frame_lease import FrameLease, FrameWriterBusy
            # The test writes to its own directory. Reserve the normal output
            # locks before any camera probe and keep them through stream shutdown.
            tracker, names = ('facial', ('lip', 'lip-v1')) if args.rust_facial else ('eye', ('eye',))
            try:
                resources.enter_context(FrameLease(names, preserve_existing=True))
            except FrameWriterBusy:
                print(f'The {tracker} tracker is in use. Stop the active {tracker} producer before running this trial.',
                      file=sys.stderr)
                return 1
            except (OSError, RuntimeError) as error:
                print(f'Could not reserve the {tracker} tracker for the trial: {error}', file=sys.stderr)
                return 1
        return _run(args, duration)


def _run(args, duration):
    if args.offline:
        try:
            print(json.dumps(offline_rehearsal(rust_eye_prediction=args.rust_eye_prediction), indent=2))
        except (ImportError, OSError, ValueError, RuntimeError) as error:
            print(f'Offline rehearsal failed: {error}', file=sys.stderr)
            return 1
        return 0
    eyes = () if args.desktop_eye_power else discover_eye_usb()
    cameras = () if args.desktop_eye_power else discover_facial_cameras()
    if args.preflight:
        checks = {}
        try:
            checks['offline'] = offline_rehearsal()
        except (ImportError, OSError, ValueError, RuntimeError) as error:
            checks['offline'] = {'error': str(error)}
        for kind in ('eye', 'lip'):
            try:
                service_command(kind, eyes, cameras)
                checks[kind] = {'target_available': True}
            except (OSError, ValueError, RuntimeError) as error:
                checks[kind] = {'target_available': False, 'error': str(error)}
        try:
            wake_hid = select_eye_hid(discover_eye_status_hid())
            service_command('eye', eyes, cameras, wake_hid=wake_hid)
            checks['eye']['keepalive_trial_available'] = True
        except (OSError, ValueError, RuntimeError) as error:
            checks['eye'].update(keepalive_trial_available=False, keepalive_error=str(error))
        available = all(checks[k]['target_available'] for k in ('eye', 'lip'))
        print(json.dumps({'mode': 'preflight', 'both_targets_available': available, 'checks': checks}, indent=2))
        return 0 if available and 'error' not in checks['offline'] else 1
    if args.run is None:
        status_nodes = set(discover_eye_status_hid())
        print(json.dumps({'mode':'sysfs-only', 'usb_devices':tracking_usb_devices(),
                          'htc_control_hid':[{'node':h.node, 'usb_topology':h.usb_topology,
                                              'readable':os.access(h.node, os.R_OK),
                                              'status_usage_matched':h in status_nodes} for h in discover_eye_hid()],
                          'eye_usb':[{'node':e.device_node, 'usb_topology':e.topology,
                                      'accessible':accessible(e.device_node)} for e in eyes],
                          'facial_candidates':[{'node':c.node, 'usb_id':c.usb_id, 'camera_id':c.camera_id, 'accessible':accessible(c.node)}
                                               for c in cameras]}, indent=2))
        return 0
    try:
        if args.run == 'hid':
            selected = select_eye_hid(discover_eye_status_hid())
            request_status = args.request_eye_status or args.eye_keepalive
            with LinuxHid(selected.node, writable=request_status) as hid:
                hid.require_usb_port(selected.usb_topology)
                hid.require_status_usage()
                if args.eye_keepalive:
                    result = observe(hid, seconds=6, max_reports=512, serial=hid.serial_bytes(), request_status=True)
                else:
                    result = observe(hid, seconds=2, request_status=request_status)
            result['eye_usb_present_before'] = bool(eyes)
            result['eye_usb_present_after'] = bool(discover_eye_usb())
            print(json.dumps(result, indent=2))
            if result['stop_reason'] in ('read_failed', 'status_request_failed', 'feature_send_failed'):
                return 1
            return 0 if result['valid_status_reports'] else 2
        wake_hid = select_eye_hid(discover_eye_status_hid()) if args.eye_keepalive else None
        if args.run == 'fixation':
            from sranipal_linux.calibration_backend import default_openvr_library, presentation_backend
            from sranipal_linux.gaze_validation import report_result
            report = {'targets': [], 'trial_complete': False}
            try:
                eye = service_command('eye', eyes, cameras, wake_hid=wake_hid, duration=50, require_fresh=False)
                eye.extend(('--association', 'wearable-only', '--startup-calibration', 'off'))
                print('Follow the dot through all five positions. Each position lasts four seconds.',
                      file=sys.stderr, flush=True)
                result = fixation_trial(eye, default_openvr_library(), backend=presentation_backend(), report=report)
            except (KeyboardInterrupt, EOFError, OSError, RuntimeError, ValueError) as error:
                report.update(trial_complete=False, error=str(error) or type(error).__name__)
                print(f"Fixation trial interrupted: {report['error']}", file=sys.stderr)
                status = report_result(report)
                return 130 if isinstance(error, KeyboardInterrupt) else status
            return report_result(result)
        lip_packing = args.lip_packing or ('query-uvc' if args.configure_facial_sensor else 'native')
        module = args.vrcft_module or Path(__file__).resolve().parents[1]/'build/vrcft-linux/SRanipalExtTrackingModule.dll'
        application = args.vrcft_dir or Path.home()/'.local/share/Steam/steamapps/common/VRCFaceTracking'
        if args.run == 'both':
            from combined_headset_trial import capture as capture_both
            eye = service_command('eye',eyes,cameras,wake_hid=wake_hid,duration=duration)
            eye.extend(('--association','wearable-only','--runtime-ports','0','0','--startup-calibration','off'))
            lip = service_command('lip',eyes,cameras,lip_packing=lip_packing,duration=duration)
            # The eye host owns both SDK families; the facial process supplies
            # matching raw predictions and images through its local event socket.
            lip.extend(('--preview', '--hosted-input'))
            if args.configure_facial_sensor:lip.append('--configure-facial-sensor')
            if args.enable_facial_stream:lip.append('--enable-facial-stream')
            print(f'Look left and right while opening and closing your mouth during the {duration}-second trial.',
                  file=sys.stderr,flush=True)
            result = capture_both(eye,lip,module,application,duration=duration)
            print(json.dumps(result,indent=2))
            return 0 if result['capture_passed'] else 2
        command = service_command(args.run, eyes, cameras, wake_hid=wake_hid, lip_packing=lip_packing, duration=duration,
                                  rust_facial=args.rust_facial, desktop_eye_power=args.desktop_eye_power)
        if args.rust_eye_prediction:
            command.append('--rust-eye-prediction')
        if args.gaze_only:
            command.extend(('--association', 'wearable-only'))
        module_trial = None
        if args.check_vrcft:
            from vrcft_eye_trial import ModuleEyeTrial, ModuleLipTrial
            if not (args.rust_facial or args.desktop_eye_power):
                command.extend(('--runtime-ports', '0', '0'))
            if args.run == 'lip':
                module_trial = ModuleLipTrial(module, application)
            else:
                module_trial = ModuleEyeTrial(module, application)
                if not args.desktop_eye_power:
                    command.extend(('--startup-calibration', 'off'))
        if args.compare_lip_packing and not args.rust_facial:
            command.append('--preview')
        if args.configure_facial_sensor:
            command.append('--configure-facial-sensor')
        if args.enable_facial_stream and not (args.rust_facial and args.configure_facial_sensor):
            command.append('--enable-facial-stream')
        if args.record_eye_events:
            command.extend(('--record-eye-events',args.record_eye_events))
            if args.record_clock_offsets:
                command.append('--record-clock-offsets')
        if args.record_eye_predictions:
            command.extend(('--record-eye-predictions', args.record_eye_predictions))
        if args.run == 'lip':
            print(f'Open and close your mouth several times during the {duration}-second trial.', file=sys.stderr, flush=True)
        elif args.check_half_open:
            print('Look left and right, then hold both eyes half open for a second, fully close and reopen them. Repeat several times.', file=sys.stderr, flush=True)
        elif not args.check_blinks and not args.check_winks:
            print(f'Look left, right, then straight ahead several times during the {duration}-second trial.', file=sys.stderr, flush=True)
        if args.check_blinks and not args.check_half_open:
            print('Look left and right, then slowly close and reopen both eyes several times.', file=sys.stderr, flush=True)
        if args.check_winks:
            target = ('one eye, then the other' if args.check_winks == 'both' else
                      f'only your {args.check_winks} eye')
            print(f'Look left and right, then wink {target}: hold it closed for a second while keeping the opposite eye open, then reopen. Repeat several times.', file=sys.stderr, flush=True)
        result = capture(args.run, command, check_blinks=args.check_blinks, check_half_open=args.check_half_open,
                         check_winks=args.check_winks,
                         compare_packing=args.compare_lip_packing, gaze_only=args.gaze_only, module_trial=module_trial, duration=duration,
                         rust_facial=args.rust_facial, rust_eye_prediction=args.rust_eye_prediction,
                         desktop_eye_power=args.desktop_eye_power)
    except (OSError, RuntimeError, ValueError) as error:
        print(f'Test unavailable: {error}', file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result['capture_passed'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
