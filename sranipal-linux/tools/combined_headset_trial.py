"""Observe both Linux producers and compare them with one VRCFaceTracking process."""
from contextlib import ExitStack
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from sranipal_linux.eye_diagnostics import read_status
from sranipal_linux.live_readout import PublicationRate, read_live_frame
from vrcft_eye_trial import CombinedModuleTrial


def capture(eye_command, lip_command, module, application, *, duration=15):
    probe = CombinedModuleTrial(module, application)
    streams = {
        'eye': {'sequence': set(), 'last': None},
        'lip': {'sequence': set(), 'last': None},
    }
    commands = {'eye': eye_command, 'lip': lip_command}
    processes = {}
    next_snapshot = 0.
    lip_rate = PublicationRate()
    facial_timing = None
    timed_out = False
    interrupted = False
    with tempfile.TemporaryDirectory(prefix='sranipal-combined-') as directory, ExitStack() as resources:
        env = dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory)

        def finish_services():
            for process in processes.values():
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
            for process in processes.values():
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

        resources.callback(finish_services)
        resources.callback(probe.close)
        for kind, command in commands.items():
            processes[kind] = subprocess.Popen(command,env=env,stdin=subprocess.DEVNULL,start_new_session=True)
        deadline = time.monotonic() + duration + 20
        try:
            while any(process.poll() is None for process in processes.values()):
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                if any(process.returncode not in (None,0) for process in processes.values()):
                    break
                for kind, state in streams.items():
                    frame = read_live_frame(kind,directory=directory,skip_identity=state['last'])
                    if frame is None:
                        continue
                    state['last'] = frame.identity
                    sequence = frame.data.frame_sequence if kind == 'eye' else frame.data.frame
                    state['sequence'].add(sequence)
                    probe.observe(frame)
                if time.monotonic() >= next_snapshot:
                    next_snapshot = time.monotonic() + .25
                    try:
                        status = read_status(directory=directory, timeout=.1, module='face')
                    except (FileNotFoundError, ConnectionError, TimeoutError):
                        pass
                    else:
                        lip_rate.observe(status.get('frames_published'), status.get('last_frame_monotonic_ns'))
                        facial_timing = {key: status.get(key) for key in (
                            'camera_reported_fps', 'superseded_frames', 'missing_driver_frames',
                            'mean_tracker_processing_ms', 'capture_to_output_samples',
                            'mean_capture_to_output_ms', 'captures_over_frame_interval')}
                        facial_timing['publication_rate_hz'] = lip_rate.hz()
                if probe.child is None and all(state['sequence'] for state in streams.values()):
                    if (Path(directory)/'eye.ports').is_file():
                        probe.start(directory)
                if probe.child is not None:
                    probe.poll()
                time.sleep(.005)
        except KeyboardInterrupt:
            interrupted = True
        except (OSError,RuntimeError,ValueError) as error:
            probe.error = str(error)
    result = probe.report()
    exits = {kind: process.returncode for kind,process in processes.items()}
    return dict(kind='eye-and-lip', service_exits=exits, facial_timing=facial_timing,
                distinct_sequences={kind:len(state['sequence']) for kind,state in streams.items()},
                trial_deadline_exceeded=timed_out, interrupted=interrupted, vrcft_module=result,
                capture_passed=result['passed'] and not timed_out and not interrupted and all(code==0 for code in exits.values()))
