"""Compare the Linux lip predictor with previews and weights from the public lip SDK."""
import argparse
import ctypes as C
import hashlib
import json
import math
import os
from pathlib import Path
import struct
import sys
import time


from .frames import LipDataV1, LipDataV2, _check_host
from .lip_shapes import LipShapeV2


def capture(library, count, seconds, *, version=2, clock=time.monotonic, sleep=time.sleep):
    samples = []
    _read_samples(library, count, seconds, version, clock, sleep, samples.append)
    return samples


def _read_samples(library, count, seconds, version, clock, sleep, accept):
    _check_host()
    if version == 1:
        module, getter, record, size_bytes = 1, 'GetLipData', LipDataV1, 128
    elif version == 2:
        module, getter, record, size_bytes = 3, 'GetLipData_v2', LipDataV2, 256
    else:
        raise ValueError('Select Lip v1 or v2')
    if C.sizeof(record) != size_bytes:
        raise RuntimeError(f'Unexpected Lip v{version} ABI size')
    sdk = C.CDLL(str(library.resolve(strict=True)))
    for name, parameters in (('Initial', [C.c_int32, C.c_void_p]), ('Release', [C.c_int32]),
                             (getter, [C.POINTER(record)])):
        fn = getattr(sdk, name)
        fn.argtypes = parameters
        fn.restype = C.c_int32
    size = 400 * 800
    marker = os.urandom(size)
    preview = (C.c_ubyte * size)()
    read = getattr(sdk, getter)
    frame = record()
    frame.image = C.addressof(preview)
    accepted = 0
    previous = None
    result = sdk.Initial(module, None)
    if result:
        raise RuntimeError(f'Lip v{version} initialization returned {result}')
    try:
        deadline = clock() + seconds
        while accepted < count and clock() < deadline:
            C.memmove(preview, marker, size)
            code = read(C.byref(frame))
            if code not in (0, 13):
                raise RuntimeError(f'{getter} returned {code}')
            if code == 0:
                pixels = bytes(preview)
                if pixels == marker:
                    raise RuntimeError('The SDK returned weights without a distinguishable camera preview')
                weights = tuple(frame.weights)
                if not all(map(math.isfinite, weights)):
                    raise ValueError('The SDK returned non-finite lip weights')
                sample = (frame.frame, frame.time, pixels, weights)
                if sample != previous:
                    accept(sample)
                    accepted += 1
                    previous = sample
            if accepted < count:
                sleep(.001)
    finally:
        code = sdk.Release(module)
        if code:
            raise RuntimeError(f'Lip v{version} release returned {code}')


_PREVIEW_SIZE = 400 * 800
_LIP_METADATA = {1: struct.Struct('<ii27f'), 2: struct.Struct('<ii60f')}


def _capture_worker(library, count, seconds, version, storage, completed, reply):
    metadata = _LIP_METADATA[version]
    stride = metadata.size + _PREVIEW_SIZE
    buffer = memoryview(storage).cast('B')

    def store(sample):
        sequence, timestamp, pixels, weights = sample
        start = completed.value * stride
        metadata.pack_into(buffer, start, sequence, timestamp, *weights)
        buffer[start + metadata.size:start + stride] = pixels
        # Publish this count only after the entire slot is in shared memory.
        completed.value += 1

    with reply:
        try:
            _read_samples(library, count, seconds, version, time.monotonic, time.sleep, store)
        except Exception as error:
            reply.send(f'{type(error).__name__}: {error}'[:1024])
        else:
            reply.send(None)


def capture_bounded(library, count, seconds, *, version=2, startup_teardown_seconds=10.):
    """Run blocking SDK calls in a child and recover its fully published records."""
    import multiprocessing
    # Spawn needs an importable target even when a caller runs this CLI via runpy.
    from .lip_validation import _capture_worker as worker

    if (version not in _LIP_METADATA or not 1 <= count <= 300 or
            not 0 < seconds <= 60 or not 0 < startup_teardown_seconds <= 60):
        raise ValueError('Invalid lip reference capture dimensions or timeout')
    metadata = _LIP_METADATA[version]
    stride = metadata.size + _PREVIEW_SIZE
    context = multiprocessing.get_context('spawn')
    storage = context.RawArray('B', count * stride)
    completed = context.RawValue('I', 0)
    reader, writer = context.Pipe(duplex=False)
    process = context.Process(target=worker, args=(library, count, seconds, version, storage, completed, writer))
    with reader, writer:
        process.start()
        try:
            writer.close()
            process.join(seconds + startup_teardown_seconds)
            if process.is_alive():
                error = f'Lip v{version} SDK exceeded the capture plus {startup_teardown_seconds:g}-second startup/teardown allowance'
            elif process.exitcode != 0:
                error = f'Lip v{version} capture worker exited with status {process.exitcode}'
            else:
                try:
                    error = reader.recv()
                except EOFError:
                    error = f'Lip v{version} capture worker exited without a result'
        finally:
            if process.is_alive():
                process.kill()
                process.join()
            process.close()
    # The worker is stopped, including on timeout. Ignore any uncommitted tail.
    length = completed.value
    if length > count:
        raise RuntimeError('Invalid completed lip capture count')
    data = memoryview(storage).cast('B')
    samples = []
    for i in range(length):
        start = i * stride
        sequence, timestamp, *weights = metadata.unpack_from(data, start)
        pixels = bytes(data[start + metadata.size:start + stride])
        samples.append((sequence, timestamp, pixels, tuple(weights)))
    return samples, error


def save_capture(path, samples, version, requested, sdk_digest):
    from .sdk_capture import save_records
    if version not in _LIP_METADATA:
        raise ValueError('Invalid lip SDK version')

    def records():
        for sequence, timestamp, pixels, weights in samples:
            if len(pixels) != _PREVIEW_SIZE or len(weights) != (27 if version == 1 else 60):
                raise ValueError('Invalid SDK preview or weight count')
            yield _LIP_METADATA[version].pack(sequence, timestamp, *weights) + pixels

    save_records(path, b'SRLIP001', version, requested, sdk_digest, len(samples), records())


def load_capture(path):
    from .sdk_capture import load_records

    def decode(version, record):
        metadata = _LIP_METADATA[version]
        sequence, timestamp, *weights = metadata.unpack_from(record)
        return sequence, timestamp, record[metadata.size:], tuple(weights)

    sizes = {version: meta.size + _PREVIEW_SIZE for version, meta in _LIP_METADATA.items()}
    return load_records(path, b'SRLIP001', sizes, decode)


def compare(samples, *, version=2):
    import numpy as np
    from .lip_tracker import LipTracker, LipTrackerV1

    if version not in (1, 2):
        raise ValueError('Select Lip v1 or v2')
    tracker = LipTrackerV1() if version == 1 else LipTracker()
    errors = []
    references = []
    predictions = []
    previous = None
    previous_timestamp = None
    timestamp_regressions = 0
    max_forward_timestamp_step = None
    previous_pixels = None
    preview_changes = 0
    gaps = 0
    skipped_sequences = repeated_sequences = backwards_sequences = 0
    for sequence, timestamp, pixels, weights in samples:
        if previous is not None:
            delta = (sequence - previous) & 0xffffffff
            if delta != 1:
                gaps += 1
                if delta == 0:
                    repeated_sequences += 1
                elif delta < 0x80000000:
                    skipped_sequences += delta - 1
                else:
                    backwards_sequences += 1
        previous = sequence
        if previous_timestamp is not None:
            elapsed = (timestamp - previous_timestamp) & 0xffffffff
            if elapsed < 0x80000000:
                max_forward_timestamp_step = max(elapsed, max_forward_timestamp_step or 0)
            else:
                timestamp_regressions += 1
        previous_timestamp = timestamp
        if previous_pixels is not None and previous_pixels != pixels:
            preview_changes += 1
        previous_pixels = pixels
        image = np.frombuffer(pixels, dtype=np.uint8).reshape(400, 800)
        replay = tracker.process_image(image, frame_sequence=sequence, timestamp_ms=timestamp)
        reference = np.asarray(weights, dtype=np.float64)
        if reference.shape != (len(replay.weights),):
            raise ValueError(f'Unexpected Lip v{version} weight count')
        if not np.isfinite(reference).all():
            raise ValueError('The SDK returned non-finite lip weights')
        prediction = np.asarray(replay.weights, dtype=np.float64)
        references.append(reference)
        predictions.append(prediction)
        errors.append(np.abs(prediction - reference))
    report = {'lip_version': version, 'frames_compared': len(errors), 'sequence_discontinuities': gaps,
              'skipped_sequence_numbers': skipped_sequences, 'repeated_sequences': repeated_sequences,
              'backwards_or_reset_sequences': backwards_sequences,
              'backwards_or_reset_timestamps': timestamp_regressions,
              'max_forward_sdk_timestamp_step': max_forward_timestamp_step, 'preview_changes': preview_changes}
    if errors:
        mean = np.mean(errors, axis=0)
        peak = np.max(errors, axis=0)
        reference_span = np.ptp(references, axis=0)
        replay_span = np.ptp(predictions, axis=0)
        names = {int(shape): shape.name for shape in LipShapeV2} if version == 2 else {}
        report['weights'] = [{'index': i, 'name': names.get(i), 'mean_absolute_error': float(mean[i]),
                              'max_absolute_error': float(peak[i]), 'reference_span': float(reference_span[i]),
                              'replay_span': float(replay_span[i])} for i in range(len(mean))]
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--sdk-library', type=Path)
    source.add_argument('--replay', type=Path, help='Compare a saved public SDK capture without loading its library')
    output = parser.add_mutually_exclusive_group()
    output.add_argument('--record-only', type=Path, metavar='FILE', help='Save SDK outputs for replay on another machine')
    output.add_argument('--save-capture', type=Path, help='Save SDK metadata, weights and camera previews to a new file')
    parser.add_argument('--version', type=int, choices=(1, 2))
    parser.add_argument('--frames', type=int)
    parser.add_argument('--seconds', type=float)
    args = parser.parse_args(argv)
    destination = args.record_only or args.save_capture
    if args.record_only and args.replay:
        parser.error('--record-only requires --sdk-library')
    if args.replay and any(v is not None for v in (args.save_capture, args.version, args.frames, args.seconds)):
        parser.error('Replay uses the version and frame count stored in the capture')
    capture_error = None
    try:
        if args.replay:
            samples, version, requested, digest = load_capture(args.replay)
        else:
            version = args.version if args.version is not None else 2
            requested = args.frames if args.frames is not None else 120
            seconds = args.seconds if args.seconds is not None else 10.
            if not 1 <= requested <= 300 or not math.isfinite(seconds) or not 0 < seconds <= 60:
                parser.error('Choose 1–300 frames and a positive timeout of at most 60 seconds')
            if destination and os.path.lexists(destination):
                raise FileExistsError(f'Capture destination already exists: {destination}')
            digest = hashlib.sha256(args.sdk_library.read_bytes()).hexdigest()
            samples, capture_error = capture_bounded(args.sdk_library, requested, seconds, version=version)
            if capture_error and not samples:
                raise RuntimeError(capture_error)
            if destination:
                save_capture(destination, samples, version, requested, digest)
        if args.record_only:
            report = dict(frames_recorded=len(samples), capture_file=str(destination), lip_version=version)
        else:
            report = compare(samples, version=version)
        report.update(requested_frames=requested, sdk_library_sha256=digest)
        if capture_error:
            report['capture_error'] = capture_error
        print(json.dumps(report, indent=2, allow_nan=False))
    except (AttributeError, OSError, RuntimeError, ValueError) as error:
        print(f'Lip comparison failed: {error}', file=sys.stderr)
        return 1
    if capture_error:
        print(f'Lip comparison failed: {capture_error}', file=sys.stderr)
        return 1
    return 0 if len(samples) == requested else 2


if __name__ == '__main__':
    raise SystemExit(main())
