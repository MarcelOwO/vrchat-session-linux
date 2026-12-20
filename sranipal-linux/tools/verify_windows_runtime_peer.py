"""Test unmodified Windows SDK and transport DLLs against the Linux runtime host."""
from concurrent.futures import ThreadPoolExecutor
import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.calibration import CalibrationSession, CalibrationReply
from sranipal_linux.calibration_control import CalibrationControl
from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.eye_service import EyeService, EyeServiceState
from sranipal_linux.eye_session import SessionState
from sranipal_linux.time_sync import TimeSyncEstimator
from sranipal_linux.limited_image_conversion import LimitedPair, LimitedImage
from sranipal_linux.gaze_filter import GazeSmoother
from sranipal_linux.frames import EyeDataV2, LipWire, LipWireV1, Verbose, publish
from sranipal_linux.lip_capture import FacialFrame
from sranipal_linux.lip_runtime import FacialRuntime
from sranipal_linux.lip_tracker import LipTrackerDual
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests


def eye_inference_frames(reference):
    import numpy as np
    from sranipal_linux.frames import EYE_IMAGE_END, EYE_VERBOSE_END, EYE_LEGACY_VALUES_END

    oracles = {}
    if reference is not None:
        from eye_oracle import EyeOracle
        oracles = {kind: EyeOracle(reference, version=version) for kind, version in ((12,1),(14,2))}
    frames = []
    publications = []
    sensor = SimpleNamespace(decode_limited_pair=lambda p: p.value, decode_timed_htc_sample=lambda p: p.value,
                             close=lambda: None)
    pattern = np.arange(20000, dtype=np.uint8).reshape(100,200)
    raw_by_pattern = {}
    with EyeRuntime(sensor, publish_eye_image=True,
                    publisher=lambda frame, eye_aux: publications.append((frame, eye_aux))) as runtime:
        for index, multiplier in enumerate([1]*32 + [1,3,7]):
            packed = pattern * multiplier
            pair = LimitedPair(*(LimitedImage(side,index,index,packed[:,side*100:(side+1)*100].tobytes())
                                 for side in (0,1)))
            camera = Verbose()
            camera.left.validity = camera.right.validity = 1
            sample = HtcCallbackSample(index, 100+index, bytes(camera))
            runtime.consume(SimpleNamespace(message=SimpleNamespace(opcode=0x508), value=pair))
            runtime.consume(SimpleNamespace(message=SimpleNamespace(opcode=0x505), value=sample))
            frame, auxiliary = publications.pop()
            expected = {12: auxiliary[EYE_VERBOSE_END:EYE_LEGACY_VALUES_END], 14: auxiliary[EYE_IMAGE_END:]}
            if oracles:
                if multiplier not in raw_by_pattern:
                    raw_by_pattern[multiplier] = runtime.pipeline.tracker.infer(packed)
                for kind, oracle in oracles.items():
                    output = oracle.step(raw_by_pattern[multiplier], left_origin_valid=True, right_origin_valid=True)
                    if struct.pack(f'<{len(output)}f', *output) != expected[kind]:
                        raise AssertionError(f'Eye module {kind} differs from original at sample {index}')
            if index >= 32:
                frames.append((frame, auxiliary, {12: expected[12]+packed.tobytes(), 14: expected[14]}))
    for kind in (12,14):
        if len({values[kind][:24] for _, _, values in frames}) < 2:
            raise AssertionError(f'Constant expression readout for module {kind}')
    return frames


def build_probe(directory, root):
    source = Path(__file__).with_name('windows_runtime_peer.c').resolve()
    hashes = {}
    for name in ('SRanipal', 'ViveSR_Client', 'libHTC_License', 'nanomsg', 'SRWorks_Log'):
        dll = root/(name+'.dll')
        shutil.copyfile(directory/dll.name, dll)
        hashes[name] = hashlib.sha256(dll.read_bytes()).hexdigest()
    if hashes['SRanipal'] not in {'58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e',
                                  'ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7'}:
        raise ValueError('Unexpected SDK build')
    subprocess.run(['winegcc','-m64',str(source),'-ladvapi32','-o','sr_runtime'], cwd=root, check=True)
    return hashes, dict(os.environ, WINEDEBUG='-all', WINEPREFIX=str(root/'prefix'))


def verify(directory, eye_frames):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        hashes, env = build_probe(directory, root)
        camera_samples = 0
        clock_results = iter((False,False,False, False,True, True))
        clock_attempts = []
        def sample_clock(deadline, *, clock_ns):
            accepted = next(clock_results)
            clock_attempts.append(accepted)
            return sensor.time_sync.update(1000,1100,1000) if accepted else False
        sensor = SimpleNamespace(decode_timed_htc_sample=lambda packet: packet.sample, close=lambda: None,
                                 state=SessionState.STREAMING, time_sync=TimeSyncEstimator(),
                                 poll=lambda deadline: (), synchronize_ctrl1_clock=sample_clock)
        service = EyeService(sensor, clock_method='ctrl1', sync_interval=100, clock=lambda:0.,
                             clock_ns=lambda: 0x123456789A * 1000, gaze_smoother=GazeSmoother(),
                             gaze_clock=lambda: camera_samples/120, publish_eye_image=True)
        service.state = EyeServiceState.STREAMING
        service.timesync_attempt_limit = 3
        runtime = service.runtime
        # This probe injects controlled SDK frame files (including partial
        # records) at individual getter/INFO calls. Select that host input
        # explicitly, so module-owned snapshots cannot mask these fixtures.
        with patch.object(runtime, 'attach_hosted_eye', None):
            host = RuntimeHost(service, module_types=(9,10,11,12,14,15))
        session = CalibrationSession()
        device_commands = []
        def calibrate(operation, *args):
            command = getattr(session, operation)(*args)
            device_commands.append((operation, args, command.opcode))
            return command
        transport = SimpleNamespace(calibration=session, calibrate=calibrate)
        dispatcher = CalibrationDispatcher(transport)
        dispatcher.set_no_local_profile()
        # One sensor read produces both SDK versions. Keep the independent pixel
        # expectation in camera row order and compare it to each Windows preview.
        sensor_frames = [FacialFrame(i, (2000+17*i)*1_000_000, bytes((x+53*i)%256 for x in range(256))*1250)
                         for i in range(3)]
        # Allow the recovered presence gate to settle before the three compared frames.
        warmup = [FacialFrame(i, (1524+17*i)*1_000_000, sensor_frames[0].pixels) for i in range(28)]
        images = iter(warmup + sensor_frames)
        face_runtime = FacialRuntime(SimpleNamespace(read=lambda: next(images), close=lambda: None),
                                     LipTrackerDual(), swap_halves=True, publish_preview=True)
        with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(root/'warmup')):
            for _ in warmup:
                face_runtime.step_host_monotonic()
        face_readback = bytearray()
        output_digests = []
        legacy_reads = 0
        calls = []
        reply_digests = []
        module_types = {}
        predictor_reads = {12: 0, 14: 0}
        handle = ContextRequests.handle
        def observe(requests, packet):
            nonlocal camera_samples, legacy_reads
            header = RuntimeRequestHeader.decode(packet[:14])
            calls.append([header.sequence, header.command, header.field0, header.field1, header.field2])
            if header.command == 17 and module_types[header.field0] == 11:
                # Advance the producer between the two calls of each SDK poll.
                if header.field1 == 1:
                    directions = (.25, .75, .25)
                    camera = Verbose()
                    camera.left.direction.x = directions[camera_samples]
                    camera.left.pupil_position.y = .5 if camera_samples == 0 else .125
                    sample = HtcCallbackSample(37+camera_samples,159+camera_samples,bytes(camera))
                    camera_samples += 1
                    runtime.consume(SimpleNamespace(message=SimpleNamespace(opcode=0x505), sample=sample))
                else:
                    replacement = EyeDataV2()
                    replacement.frame_sequence = 900
                    replacement.timestamp = 901
                    publish(replacement, directory=root/'frames')
            elif header.command == 17 and module_types[header.field0] in (12,14):
                kind = module_types[header.field0]
                read_index = predictor_reads[kind]
                predictor_reads[kind] += 1
                if kind == 14 and read_index == 0:
                    publish(EyeDataV2(), directory=root/'frames', eye_aux=bytes(20224))
                elif read_index == int(kind==14):
                    fixture = EyeDataV2()
                    fixture.frame_sequence, fixture.timestamp = 37, 159
                    legacy = struct.pack('<6f', *((12+i)/64 for i in range(6)))
                    modern = struct.pack('<30f', *((14+i)/64 for i in range(30)))
                    image = (bytes(range(256))*79)[:20000]
                    publish(fixture, directory=root/'frames', eye_aux=bytes(Verbose())+legacy+image+modern)
                else:
                    frame, auxiliary, _ = eye_frames[read_index-1-int(kind==14)]
                    publish(frame, directory=root/'frames', eye_aux=auxiliary)
            elif header.command == 17 and module_types[header.field0] == 10:
                legacy_reads += 1
                if legacy_reads == 1:
                    legacy_lip = LipWireV1()
                    legacy_lip.frame, legacy_lip.time = 77, 881
                    legacy_lip.weights[:] = [(26-i)/32 for i in range(27)]
                    publish(legacy_lip, directory=root/'frames', preview=bytes(reversed(range(256))) * 1250)
                else:
                    image = sensor_frames[legacy_reads-2].pixels
                    preview = b''.join(image[i+400:i+800]+image[i:i+400] for i in range(0,len(image),800))
                    versions = face_runtime.step_host_monotonic()
                    digests = []
                    for output in versions:
                        weights = bytes(output.weights)
                        digests.append(hashlib.sha256(weights).hexdigest())
                        face_readback.extend(weights)
                        face_readback.extend(preview)
                    output_digests.append(digests)
            elif header.command == 17 and legacy_reads == 0:
                read_number = sum(call[1] == 17 for call in calls)
                if read_number >= 2:
                    frame = LipWire()
                    frame.frame = read_number
                    frame.time = read_number * 11
                    frame.weights[:] = [i / 64 for i in range(60)]
                    preview = bytes(range(256)) * 1250 if read_number == 4 else None
                    publish(frame, directory=root/'frames', preview=preview)
            if header.command == 21 and module_types[header.field0] == 11:
                callback_frame = EyeDataV2()
                callback_frame.frame_sequence, callback_frame.timestamp = 725, 917
                camera = Verbose()
                camera.left.validity, camera.left.direction.x = 1, .375
                publish(callback_frame, directory=root/'frames', eye_aux=bytes(camera)+bytes(20024))
            elif header.command == 21 and module_types[header.field0] in (12,14):
                callback_frame = EyeDataV2()
                callback_frame.frame_sequence, callback_frame.timestamp = 725, 917
                legacy = struct.pack('<6f', *((12+i)/64 for i in range(6)))
                modern = struct.pack('<30f', *((14+i)/64 for i in range(30)))
                pixels = (bytes(range(256))*79)[:20000]
                publish(callback_frame, directory=root/'frames', eye_aux=bytes(Verbose())+legacy+pixels+modern)
            elif header.command == 21 and legacy_reads == 4 and module_types[header.field0] in (9,10,15):
                for record in (LipWireV1(), LipWire()):
                    record.frame, record.time = 981, 5012
                    record.weights[:] = [i/64 for i in range(len(record.weights))]
                    publish(record, directory=root/'frames', preview=bytes(range(256))*1250)
            if header.command == 20 and header.field1 == 15:
                with ThreadPoolExecutor(1) as pool:
                    pending = pool.submit(handle,requests,packet)
                    if not service.timesync_requests.requested.wait(.25):
                        raise AssertionError('Clock request did not reach the eye service')
                    while service.timesync_requests.requested.is_set() or service._timesync_pending is not None:
                        service.step(1.)
                    return pending.result(timeout=1)
            reply = handle(requests, packet)
            if header.command == 19 and header.field1 == 4 and host.service.calibration_control is None:
                host.service.calibration_control = CalibrationControl(dispatcher)
            if header.command == 20 and 7 <= header.field1 <= 12:
                dispatcher.advance()
                cmd = session.pending.command
                # The first collected point is rejected. A second user submission succeeds.
                status = 0x20000508 if cmd.opcode == 1031 and sum(c[2] == 1031 for c in device_commands) == 1 else 0
                session.accept(CalibrationReply(cmd.message_id, cmd.opcode, status))
                dispatcher.advance()
            if header.command == 10:
                _, status, module_id = struct.unpack('<Hii', reply)
                if status == 0:
                    module_types[module_id] = header.field0
            return reply

        def record_reply(requests, packet):
            reply = observe(requests, packet)
            sequence, command = struct.unpack_from('<HH', packet, 4)
            reply_digests.append([sequence, command, len(reply), hashlib.sha256(reply).hexdigest()])
            return reply

        try:
            # Original client accepts port numbers 1000..9999.
            for port in range(8100, 9999, 2):
                try:
                    master, alive = host.start(port, port+1)
                    break
                except OSError as error:
                    if error.errno != errno.EADDRINUSE:
                        raise
            else:
                raise RuntimeError('No available reference port pair')
            with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(root/'frames')), patch.object(ContextRequests, 'handle', record_reply):
                probe = subprocess.run([root/'sr_runtime.exe',str(master),str(alive)], cwd=root, env=env,
                                       stdout=subprocess.PIPE, text=True, timeout=60)
                if probe.returncode:
                    raise AssertionError((probe.returncode, probe.stdout, calls))
                for kind in (12,14):
                    expected_bytes = b''.join(values[kind] for _, _, values in eye_frames)
                    if (root/f'eye-{kind}.bin').read_bytes() != expected_bytes:
                        raise AssertionError(f'Windows eye module {kind} inference readback differs')
                if (root/'facial-readback.bin').read_bytes() != face_readback or len(output_digests)!=3:
                    raise AssertionError('Windows facial weights or packed preview differ from Linux inference')
                if any(len(set(version)) < 2 for version in zip(*output_digests)):
                    raise AssertionError('Facial inference produced constant weights throughout the trial')
        finally:
            face_runtime.close()
            host.close()
            service.close()
            subprocess.run(['wineserver','-k'], env=env, check=False, timeout=15)
            subprocess.run(['wineserver','-w'], env=env, check=True, timeout=15)
    expected = [1,10,10,11,11,12,12,16,21,17,17,17,17,13,13,10,19,11,12]
    expected += [19,19,20,19,17,17,19,17,17,19,20,17,17,20,19,19]
    expected += [20,20,10,20,21]
    expected += [10,19,19,20] + [20,20,20]*7 + [20,13]
    expected += [10,11,18,12,21] + [17]*4 + [13,10,11,18,12,21] + [17]*5 + [13]
    expected += [10,10,11,11,12,12,16,17]
    expected += [10,10,11,11,12,12,16] + [17,17]*3 + [10,21,17,10,21,10,21] + [13,13,13,13]
    if [call[1] for call in calls] != expected:
        raise AssertionError(f'Unexpected module lifecycle requests: {calls}')
    if clock_attempts != [False,False,False, False,True, True]:
        raise AssertionError(f'Unexpected clock attempts: {clock_attempts}')
    expected_device_commands = [
        ('set_lens_configuration', ((31.25,0.,0.),(-31.25,0.,0.)), 1470),
        ('start', (), 1010), ('clear', (), 1060),
        ('collect', ((-250.,-500.,1000.),), 1031), ('collect', ((-250.,-500.,1000.),), 1031),
        ('compute', (), 1070), ('stop', (), 1020),
    ]
    if device_commands != expected_device_commands:
        raise AssertionError(f'Unexpected calibration commands: {device_commands}')
    return dict(registry_backend=host.registry_backend, output_backend=host.output_backend,
                control_backend=host.control_backend, transport_backend=host.transport_backend, dll_sha256=hashes,
                inferred_lip_weights_sha256_v1_v2=output_digests, calibration_device_commands=device_commands,
                sdk_output=probe.stdout.splitlines(), request_headers=calls, reply_sha256=reply_digests)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sdk_directories', type=Path, nargs='+')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--eye-reference', type=Path, help='Also compare prediction vectors to the original EyePredictionModule.dll kernels')
    args = parser.parse_args()
    eye_frames = eye_inference_frames(args.eye_reference)
    report = {'scope':'Windows SDK under Wine, isolated registry and runtime process-name fixture, Linux host with synthetic facial and camera-only eye frames, calibration dispatcher with simulated device acknowledgments. No capture or physical hardware.',
              'header_fields':['sequence','command','field0','field1','field2'],
              'eye_kernel_sha256':hashlib.sha256(args.eye_reference.read_bytes()).hexdigest() if args.eye_reference else None,
              'reference_builds':[verify(directory,eye_frames) for directory in args.sdk_directories]}
    args.output.write_text(json.dumps(report, indent=2)+'\n')
