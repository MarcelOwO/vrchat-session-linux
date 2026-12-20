"""Match both camera model pipelines inside individual isolated VRCFT update replies."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import unittest

from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.rust_eye_predictor import RustEyePredictor
from sranipal_linux.rust_library import default_library
from sranipal_linux.tobii_link import UsbServiceMessage
from test_rust_eye_replay_vrcft import FRAME_COUNT, ReplayTrial, records
from test_rust_facial_runtime import ASSETS, EXE, command, environment, expression_patterns, write_replay
from test_rust_facial_vrcft import APPLICATION, MODULE, TRIAL
from test_rust_hosted_eye_prediction import STEREO_LEVELS, private_runtime, source


class JointTrial(TRIAL.CombinedModuleTrial):
    def __init__(self):
        super().__init__(MODULE, APPLICATION)
        self.eye_reference = ReplayTrial()
        self.lip_sequences = set()
        self.joint_eyes = set()
        self.fractional = {}

    def observe(self, frame):
        super().observe(frame)
        if frame.kind == 'eye':
            self.eye_reference.observe(frame)
        else:
            self.lip_sequences.add(frame.data.frame)

    def match_update(self, body):
        before = self.matches
        super().match_update(body)
        if self.matches == before:
            return
        eyes, _ = TRIAL.ModuleEyeTrial.read_update(body)
        lips, _ = TRIAL.ModuleLipTrial.read_update(body)
        sequence, stamp = self.eye_reference.samples[eyes]
        self.joint_eyes.add(sequence)
        if .3 < eyes[3] < .7 and .3 < eyes[7] < .7 and abs(eyes[3] - eyes[7]) > .05:
            self.fractional[sequence, lips] = (stamp, eyes)

    def matched_predictions(self):
        names = [name for name, _ in TRIAL.ModuleLipTrial.shapes]
        pairs = sorted(self.fractional, key=lambda item: item[1][0])
        shapes = {name: max(p[i] for _, p in pairs) - min(p[i] for _, p in pairs)
                  for i, name in enumerate(names)} if pairs else {}
        examples = []
        examples_at_extremes = (pairs[0], pairs[-1]) if pairs else ()
        for seq, lips in examples_at_extremes:
            stamp, eyes = self.fractional[seq, lips]
            examples.append(dict(eye_sdk_sequence=seq, eye_sdk_timestamp_ms=stamp,
                gaze_x=[eyes[0], eyes[4]], eyelid_openness=[eyes[3], eyes[7]],
                facial_shapes=dict(zip(names, lips))))
        return dict(distinct_joint_eye_frames=len(self.joint_eyes),
            distinct_fractional_eye_frames=len({seq for seq, _ in pairs}),
            distinct_fractional_eye_frames_by_more_open_eye={
                side: len({seq for (seq, _), (_, eyes) in self.fractional.items()
                           if (eyes[3] > eyes[7]) == (side == 'left')}) for side in ('left', 'right')},
            distinct_facial_vectors_with_fractional_eyelids=len({lips for _, lips in pairs}),
            facial_shape_spans_with_fractional_eyelids=shapes,
            low_and_high_jaw_examples=examples)


class SharedClientTrial(JointTrial):
    """Count joint replies carrying new samples within a confirmed ownership phase."""
    def __init__(self):
        super().__init__()
        self.phase = None
        self.phase_reports = {}
        self.known_lips = set()
        self.peer_process = None
        self.peer_initial = self.peer_release = None

    def begin_phase(self, name, host, expected_pids):
        with host._lock:
            reg = host._module_registry
            handles = {kind: reg.modules[kind] for kind in (9, 11, 14, 15)}
            owners = {kind: sorted(reg.owners[handle]) for kind, handle in handles.items()}
            if any(pids != sorted(expected_pids) for pids in owners.values()):
                raise AssertionError(f'{name} expected {sorted(expected_pids)}, observed {owners}')
            if any(reg.states[h] != 2 for h in handles.values()):
                raise AssertionError(f'{name} has a stopped camera or predictor')
        self.phase = name
        self.phase_start = time.monotonic_ns()
        self.prior_lips = self.known_lips.copy()
        self.new_lips = {}
        self.matched_eyes = set()
        self.matched_lips = {}
        self.phase_reports[name] = {'owners_by_kind': owners}

    def observe(self, frame):
        super().observe(frame)
        if frame.kind == 'lip':
            values = TRIAL.ModuleLipTrial.sdk_values(frame.data)
            self.known_lips.add(values)
            if (self.phase not in (None, 'done') and frame.published_monotonic_ns > self.phase_start
                    and values not in self.prior_lips):
                self.new_lips.setdefault(values, frame.data.frame)

    def match_update(self, body):
        before = self.matches
        super().match_update(body)
        if self.phase in (None, 'done') or self.matches == before:
            return
        eyes, _ = TRIAL.ModuleEyeTrial.read_update(body)
        lips, _ = TRIAL.ModuleLipTrial.read_update(body)
        if self.latest_samples[eyes] > self.phase_start and lips in self.new_lips:
            self.matched_eyes.add(self.eye_reference.samples[eyes][0])
            self.matched_lips[lips] = self.new_lips[lips]

    def advance(self, host, cleanup):
        if not self.initialized or self.phase == 'done':
            return
        vrcft = self.child.pid
        if self.phase is None:
            self.begin_phase('before', host, {vrcft})
            return
        if len(self.matched_eyes) < 8 or len(self.matched_lips) < 6:
            return
        jaw_span = max(v[0] for v in self.matched_lips) - min(v[0] for v in self.matched_lips)
        if jaw_span < .02:
            return
        self.phase_reports[self.phase].update(
            distinct_fresh_eye_sequences=len(self.matched_eyes),
            eye_sequence_range=[min(self.matched_eyes), max(self.matched_eyes)],
            distinct_new_facial_vectors=len(self.matched_lips),
            jaw_open_span=jaw_span,
            facial_first_seen_sequence_range=[min(self.matched_lips.values()), max(self.matched_lips.values())])
        if self.phase == 'before':
            script = Path(__file__).with_name('test_rust_host_registry_clients.py')
            env = dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(host.ports[0]))
            self.peer_process = subprocess.Popen([sys.executable, script, '--joint-sdk-peer'],
                env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            cleanup.callback(stop_child, self.peer_process)
            if not select.select([self.peer_process.stdout], [], [], 5)[0]:
                raise TimeoutError('Peer SDK initialization timed out')
            self.peer_initial = json.loads(self.peer_process.stdout.readline())
            if self.peer_initial != [0, 0]:
                raise AssertionError(f'Peer SDK Initial returned {self.peer_initial}')
            self.begin_phase('during', host, {vrcft, self.peer_process.pid})
        elif self.phase == 'during':
            output, _ = self.peer_process.communicate('release\n', timeout=5)
            self.peer_release = json.loads(output)
            if self.peer_release != [0, 0] or self.peer_process.returncode != 0:
                raise AssertionError(f'Peer SDK Release returned {self.peer_release} (exit {self.peer_process.returncode})')
            self.begin_phase('after', host, {vrcft})
        else:
            self.phase = 'done'

    def sharing_report(self):
        if self.phase != 'done':
            raise AssertionError(f'No complete before/during/after result: phase={self.phase}, '
                                 f'observations={self.phase_reports}')
        for previous, current in (('before', 'during'), ('during', 'after')):
            for key in ('eye_sequence_range', 'facial_first_seen_sequence_range'):
                if self.phase_reports[current][key][0] <= self.phase_reports[previous][key][1]:
                    raise AssertionError(f'Overlapping {key} in {previous} and {current}: {self.phase_reports}')
        return dict(vrcft_pid=self.child.pid, peer_pid=self.peer_process.pid, peer_exit=self.peer_process.returncode,
                    peer_initial=self.peer_initial, peer_release=self.peer_release, phases=self.phase_reports)


def stop_child(child):
    if child.poll() is None:
        child.kill()
    child.communicate(timeout=3)


def run(*, shared_client=False):
    with tempfile.TemporaryDirectory(prefix='srl-joint-predict-') as directory, ExitStack() as owned:
        root = Path(directory)
        owned.enter_context(private_runtime(root))
        first, second = expression_patterns()
        images = (([first] * 12 + [second] * 12) * 8 if shared_client else
                  ([first] * 32 + [second] * 32) * 3)
        recording = root / 'face-images.bin'
        write_replay(recording, images)
        predictor = owned.enter_context(RustEyePredictor(ASSETS))
        sequence = 1
        service = source(predictor, lambda: 1. + .012 * sequence)
        runtime = service.runtime
        owned.callback(runtime.close)
        host = RuntimeHost(service, announce=True, external_face=True, external_face_input=True,
                           registry_backend='rust', callback_backend='rust', output_backend='rust', control_backend='rust',
                           transport_backend='rust')
        host.start(0, 0)
        owned.callback(host.close)
        trial = SharedClientTrial() if shared_client else JointTrial()
        producer = subprocess.Popen(command(recording, root, '--hosted-input', '--replay-fps', '32'),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=environment(root), text=True)
        owned.callback(stop_child, producer)
        stream = iter(records(STEREO_LEVELS))
        deadline = time.monotonic() + 20
        next_eye = 0.
        previous_lip = None
        snapshots = {14: set(), 15: set()}
        try:
            while producer.poll() is None:
                now = time.monotonic()
                if now >= deadline:
                    raise TimeoutError(f'Joint replay did not finish: {trial.report()}')
                if sequence <= FRAME_COUNT and (sequence == 1 or trial.initialized) and now >= next_eye:
                    for message, offset in stream:
                        runtime.session.offset = offset
                        if message.opcode == 0x505:
                            sequence += 1
                        runtime.consume(UsbServiceMessage(0, message))
                        if message.opcode == 0x505:
                            trial.observe(read_live_frame('eye', directory=root))
                            break
                    next_eye = now + .028
                lip = read_live_frame('lip', directory=root, skip_identity=previous_lip)
                if lip is not None:
                    trial.observe(lip)
                    previous_lip = lip.identity
                if trial.child is None and previous_lip is not None and host.facial_input_status()['delivered']:
                    trial.start(root)
                if trial.child is not None:
                    trial.poll()
                    if shared_client:
                        trial.advance(host, owned)
                    for kind, engine in ((14, host._hosted_eye), (15, host._hosted_facial)):
                        sample = engine.read(kind)
                        if sample is not None:
                            snapshots[kind].add(sample.identity)
                time.sleep(.002)
            stdout, stderr = producer.communicate(timeout=3)
            if producer.returncode:
                raise RuntimeError(f'Rust facial replay exited {producer.returncode}: {stderr}')
            face = json.loads(stdout)
            facial_input = host.facial_input_status()
            contexts = host.context_count
            with host._lock:
                reg = host._module_registry
                links = sorted([reg.kind_for_handle(src), reg.kind_for_handle(dst)] for src, dst in reg.links)
        finally:
            trial.close()
        return {'eye': dict(frames=runtime.frames_published, **predictor.inference_cache_info),
                'facial': dict(input_frames=len(images), published=face['metrics']['frames_published'],
                    model_runs=face['model_runs'], distinct_sdk_sequences=len(trial.lip_sequences),
                    expression_gate_frames=face['metrics']['expression_gate_frames']),
                'host': dict(registry_backend=host.registry_backend, callback_backend=host.callback_backend,
                    output_backend=host.output_backend, control_backend=host.control_backend, transport_backend=host.transport_backend,
                    registered_connections=contexts, camera_predictor_links=links,
                    facial_input_deliveries=facial_input['delivered'],
                    facial_input_callback_errors=facial_input['callback_errors'],
                    distinct_eye_v2_snapshots=len(snapshots[14]), distinct_lip_v2_snapshots=len(snapshots[15])),
                'module': trial.report(), 'matched_predictions': trial.matched_predictions(),
                **({'shared_client': trial.sharing_report()} if shared_client else {})}


def verify(report):
    check = unittest.TestCase()
    eye, face, host, module, matched = [report[key] for key in ('eye', 'facial', 'host', 'module', 'matched_predictions')]
    check.assertEqual(eye, dict(frames=FRAME_COUNT, actual_model_runs=3, cache_hits=FRAME_COUNT-3), report)
    check.assertEqual(face['published'], face['input_frames'], report)
    check.assertGreaterEqual(face['model_runs'], 2, report)
    check.assertGreater(face['expression_gate_frames'], 32, report)
    for backend in ('registry_backend', 'callback_backend', 'output_backend', 'control_backend', 'transport_backend'):
        check.assertEqual(host[backend], 'rust', report)
    check.assertEqual(host['registered_connections'], 1, report)
    for link in ([11, 14], [9, 15]):
        check.assertIn(link, host['camera_predictor_links'], report)
    for field in ('distinct_eye_v2_snapshots', 'distinct_lip_v2_snapshots', 'facial_input_deliveries'):
        check.assertGreater(host[field], 32, report)
    check.assertEqual(host['facial_input_callback_errors'], 0, report)
    check.assertTrue(module['passed'], report)
    for field in ('left_gaze_component_span', 'right_gaze_component_span'):
        check.assertGreater(module[field], .2, report)
    for n in matched['distinct_fractional_eye_frames_by_more_open_eye'].values():
        check.assertGreaterEqual(n, 8, report)
    check.assertGreaterEqual(matched['distinct_fractional_eye_frames'], 32, report)
    check.assertGreaterEqual(matched['distinct_facial_vectors_with_fractional_eyelids'], 8, report)
    spans = matched['facial_shape_spans_with_fractional_eyelids']
    for shape, minimum in (('JawOpen', .08), ('JawLeft', .02), ('MouthClosed', .08), ('CheekPuffRight', .02)):
        check.assertGreater(spans.get(shape, 0.), minimum, report)


@unittest.skipUnless(EXE.is_file() and default_library().is_file() and MODULE.is_file() and
    MODULE.with_name('libSRanipal.so').is_file() and (APPLICATION/'VRCFaceTracking.ModuleProcess').is_file(),
    'Requires the Rust facial producer, Rust predictor library and compiled Linux VRCFT module')
class JointRustPredictionTests(unittest.TestCase):
    def test_both_camera_models_reach_the_same_unified_update(self):
        verify(run())


if __name__ == '__main__':
    if sys.argv[1:] in (['--report'], ['--shared-client-report']):
        shared_client = sys.argv[1] == '--shared-client-report'
        report = run(shared_client=shared_client)
        verify(report)
        print(json.dumps({'scope': 'Generated stereo eye images, timed wearable gaze and facial camera images with SRanipal model weights in both Rust predictors. An isolated VRCFaceTracking.ModuleProcess connects to a temporary Python ViveSR host. Rust publishes the host ports and handles its connections, module registry, polling codec and callback delivery.',
            'hardware_tested': False,
            'timing': 'The eye replay ends first. Polling continues until facial EOF, including replies after the last eye frame has expired.',
            'matching': f'In a single module reply, all eight eye fields and {len(TRIAL.ModuleLipTrial.shapes)} facial shapes must exactly match recent SDK frame publications (500 ms). Changing gaze identifies the eye SDK frame and timestamp. Facial shapes can repeat across frames. The module reads published frame data; the host separately receives facial model output over the hosted-input socket.',
            **({'shared_client_matching': 'A phase starts after verifying its exact PID owner set for all four modules. Each counted unified reply matches a gaze published after that boundary and a facial vector first observed after it. Each phase requires at least eight distinct eye sequences, six new facial vectors and 0.02 of jaw-open movement. The SDK peer releases eye v2 and lip v2 and exits normally.'}
               if shared_client else {}),
            'command': 'OPENBLAS_NUM_THREADS=2 PYTHONPATH=src:tests .venv/bin/python tests/test_rust_joint_prediction_vrcft.py ' + sys.argv[1],
            'sha256': {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
                       (default_library(), EXE, MODULE, MODULE.with_name('libSRanipal.so'), APPLICATION/'VRCFaceTracking.ModuleProcess')},
            'trial': report}, indent=2))
    else:
        unittest.main()
