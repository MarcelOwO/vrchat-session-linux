"""Capture SRanipal SDK eye predictions and replay their stereo previews on Linux."""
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

from .frames import EyeData, _check_host
from .sdk_capture import load_records, save_records

# Only the origin-valid flags from the camera measurement feed the predictor.
_META = struct.Struct('<iiBB6f')
_IMAGE = 20000
_ZERO_IMAGE = bytes(_IMAGE)
_MAGIC = b'SREYE001'


def capture(library, count, seconds, *, clock=time.monotonic, sleep=time.sleep):
    _check_host()
    if C.sizeof(EyeData) != 216:
        raise RuntimeError('Unexpected Eye v1 ABI size')
    sdk = C.CDLL(str(library.resolve(strict=True)))
    sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
    sdk.Release.argtypes = [C.c_int32]
    read = sdk.GetEyeDataAndImage
    pointer = C.POINTER(C.c_void_p)
    read.argtypes = [C.POINTER(EyeData), pointer, pointer]
    frame = EyeData()
    pixels = (C.c_ubyte * _IMAGE)()
    values = (C.c_float * 6)()
    image_ptr, values_ptr = (C.c_void_p(C.addressof(buffer)) for buffer in (pixels, values))
    marker = os.urandom(_IMAGE)
    samples = []
    status = sdk.Initial(0, None)
    if status:
        raise RuntimeError(f'Eye v1 initialization returned {status}')
    try:
        deadline = clock() + seconds
        while len(samples) < count and clock() < deadline:
            C.memmove(pixels, marker, _IMAGE)
            values[:] = [float('nan')] * 6
            status = read(C.byref(frame), C.byref(image_ptr), C.byref(values_ptr))
            if status == 0:
                image = bytes(pixels)
                if image == marker or not all(map(math.isfinite, values)):
                    raise ValueError('SDK returned incomplete eye image or prediction values')
                meta = _META.pack(frame.frame_sequence, frame.timestamp, frame.verbose.left.validity & 1,
                                  frame.verbose.right.validity & 1, *values)
                record = meta + image
                if not samples or record != samples[-1]:
                    samples.append(record)
            elif status != 13:
                raise RuntimeError(f'GetEyeDataAndImage returned {status}')
            if len(samples) < count:
                sleep(.001)
    finally:
        status = sdk.Release(0)
        if status:
            raise RuntimeError(f'Eye v1 release returned {status}')
    return samples


def compare(records, version=1):
    import numpy as np
    from .eye_tracker import EyeTracker

    if version not in (1, 2):
        raise ValueError('Unsupported eye capture version')
    if version == 2:
        from .eye_validation_v2 import META as meta
    else:
        meta = _META
    tracker = EyeTracker()
    previous = None
    gaps = changes = 0
    errors = []
    references = []
    origin_counts = [0, 0]
    blank = 0
    for record in records:
        sequence, timestamp, left, right, *values = meta.unpack_from(record)
        if left > 1 or right > 1 or not all(map(math.isfinite, values)):
            raise ValueError('Invalid SDK measurement flags or predictor values')
        pixels = record[meta.size:]
        origin_counts[0] += left
        origin_counts[1] += right
        blank += pixels == _ZERO_IMAGE
        image = np.frombuffer(pixels, dtype=np.uint8).reshape(100, 200)
        if previous is not None:
            gaps += ((sequence - previous[0]) & 0xffffffff) != 1
            changes += pixels != previous[1]
        previous = sequence, pixels
        output = tracker.process_image(image, frame_sequence=sequence, timestamp_ms=timestamp,
                                       left_origin_valid=bool(left), right_origin_valid=bool(right))
        references.append(values)
        errors.append(np.abs(np.asarray(output.processed[:len(values)]) - values))
    report = dict(frames_compared=len(records), sequence_discontinuities=gaps, preview_changes=changes,
                mean_absolute_error=np.mean(errors, axis=0).tolist() if errors else None,
                max_absolute_error=np.max(errors, axis=0).tolist() if errors else None,
                reference_span=np.ptp(references, axis=0).tolist() if errors else None)
    if version == 2:
        report.update(eye_version=2, slots_compared=30, zero_previews=blank,
                      origin_valid_frames=dict(zip(('left', 'right'), origin_counts)))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--sdk-library', type=Path)
    source.add_argument('--replay', type=Path)
    output = parser.add_mutually_exclusive_group()
    output.add_argument('--record-only', type=Path, metavar='FILE', help='Save SDK outputs for replay on another machine')
    output.add_argument('--save-capture', type=Path)
    parser.add_argument('--version', type=int, choices=(1, 2), help='SDK version to record (default 1)')
    parser.add_argument('--frames', type=int)
    parser.add_argument('--seconds', type=float)
    args = parser.parse_args(argv)
    destination = args.record_only or args.save_capture
    extra = {}
    if args.record_only and args.replay:
        parser.error('--record-only requires --sdk-library')
    try:
        if args.replay:
            if any(v is not None for v in (args.frames, args.seconds, args.save_capture, args.version)):
                parser.error('Replay uses the settings from the saved capture')
            records, version, requested, digest = load_records(
                args.replay, _MAGIC, {1: _META.size + _IMAGE, 2: struct.calcsize('<iiBB30f') + _IMAGE},
                lambda version, record: record)
        else:
            requested = 120 if args.frames is None else args.frames
            seconds = 10. if args.seconds is None else args.seconds
            if not 1 <= requested <= 300 or not 0 < seconds <= 60:
                parser.error('Choose 1–300 frames and a positive timeout of at most 60 seconds')
            if destination and os.path.lexists(destination):
                raise FileExistsError(f'Capture destination already exists: {destination}')
            digest = hashlib.sha256(args.sdk_library.read_bytes()).hexdigest()
            version = args.version or 1
            if version == 2:
                from .eye_validation_v2 import capture as capture_v2
                records, extra = capture_v2(args.sdk_library, requested, seconds)
            else:
                records = capture(args.sdk_library, requested, seconds)
            if destination:
                save_records(destination, _MAGIC, version, requested, digest, len(records), records)
        if args.record_only:
            report = dict(frames_recorded=len(records), capture_file=str(destination), eye_version=version)
        else:
            report = compare(records, version)
        report.update(extra)
        report.update(requested_frames=requested, sdk_library_sha256=digest)
        print(json.dumps(report, indent=2, allow_nan=False))
        return 0 if len(records) == requested else 2
    except (AttributeError, OSError, RuntimeError, ValueError) as error:
        print(f'Eye comparison failed: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
