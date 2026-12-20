"""Verify bilateral partial closure and side-specific winks through three public Eye v2 SDKs.

Run in a private loopback namespace with the SDK directories used by
tests/verify_windows_fixation_excursions.py. No headset or image model is used.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace

from sranipal_linux.eyelid_validation import EyelidTrial
from sranipal_linux.frames import EyeDataV2, publish
from verify_windows_fixation_excursions import DEFAULT_HOST, SDK, linux_trial, sha, windows_trial


OPEN, HALF, CLOSED = (1., 1.), (.5, .5), (0., 0.)
LEFT, RIGHT = (0., 1.), (1., 0.)
# Each new pair represents an independent SDK sample. A repeated poll makes
# a new call to the getter on the same publication, without rewriting the file.
REPEAT = 'poll same frame'
BLINK = [OPEN, CLOSED, OPEN]
CASES = (
    # name, SDK polls, longest simultaneous half-open ms, expected wink sides
    ('bilateral_half', [OPEN] + [HALF] * 11 + BLINK, 500, ()),
    ('left_wink', [OPEN] + [LEFT] * 11 + [OPEN], 0, ('left',)),
    ('right_wink', [OPEN] + [RIGHT] * 11 + [OPEN], 0, ('right',)),
    ('both_winks', [OPEN] + [LEFT] * 11 + [OPEN] + [RIGHT] * 11 + [OPEN], 0, ('left', 'right')),
    ('separate_holds', [OPEN] + [(.5, 1.)] * 11 + [(1., .5)] * 11 + BLINK, 0, ()),
    ('repeat_one_half', [OPEN, HALF] + [REPEAT] * 10 + BLINK, 0, ()),
    ('gap_in_half', [OPEN] + [HALF] * 6 + [None] + [HALF] * 5 + BLINK, 200, ()),
    ('gap_in_wink', [OPEN] + [LEFT] * 6 + [None] + [LEFT] * 5 + [OPEN], 0, ()),
)


def publish_eyes(directory, sequence, left, right):
    frame = EyeDataV2(frame_sequence=sequence, timestamp=sequence * 50)
    for eye, openness in ((frame.verbose.left, left), (frame.verbose.right, right)):
        eye.validity, eye.openness = 8, openness
    values = (0., 0., left, right)
    legacy = struct.pack('<6f', *values, 0., 0.)
    modern = struct.pack('<30f', *values, *([0.] * 26))
    publish(frame, directory=directory, eye_aux=bytes(frame.verbose) + legacy + bytes(20000) + modern)
    return frame


def trial(directory, getter):
    digest = hashlib.sha256()
    result = {}
    sequence = 0
    for name, polls, hold_ms, wink_sides in CASES:
        eyelids = EyelidTrial()
        for tick, item in enumerate(polls):
            if item is None:
                (directory / 'eye.frame').unlink()
                if getter() is not None:
                    raise AssertionError(f'{name}: expected DATA_NOT_FOUND')
                digest.update(b'\x0d')
                eyelids.observe(None, source='public-sdk')
                continue
            if item != REPEAT:
                sequence += 1
                expected = publish_eyes(directory, sequence, *item)
            actual = getter()
            if actual is None or bytes(actual) != bytes(expected):
                raise AssertionError(f'{name} poll {tick}: Eye v2 frame or status differs')
            digest.update(b'\0' + bytes(actual))
            frame = SimpleNamespace(data=actual, identity=(actual.frame_sequence, actual.timestamp),
                                    published_monotonic_ns=tick * 50_000_000)
            eyelids.observe(frame, source='public-sdk')
        winks = {side: eyelids.wink_passed(side) for side in ('left', 'right', 'both')}
        wanted = {side: (wink_sides == (side,) if side != 'both' else len(wink_sides) == 2) for side in winks}
        actual = (eyelids.half_open_passed(), eyelids.binocular_hold_ns / 1e6, winks)
        if actual != (hold_ms >= 500, hold_ms, wanted):
            raise AssertionError(f'{name}: unexpected gesture result {actual}')
        result[name] = dict(polls=len(polls), final_segment_binocular_half_open_ms=actual[1], half_open_passed=actual[0],
                            directed_wink_passed=winks)
    return result, digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('windows_sdks', nargs=2, type=Path)
    parser.add_argument('--linux-sdk', default=SDK, type=Path)
    parser.add_argument('--host', default=DEFAULT_HOST, type=Path)
    args = parser.parse_args()
    clients = []
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        host = args.host.resolve()
        results, digest = linux_trial(root, args.linux_sdk.resolve(), host, trial)
        for index, sdk in enumerate(args.windows_sdks):
            build = root / str(index)
            build.mkdir()
            windows, sdk_digest, hashes = windows_trial(build, sdk.resolve(), host, trial)
            if results != windows or digest != sdk_digest:
                raise AssertionError('Getter bytes, status or gesture results differed between SDKs')
            clients.append(dict(sdk_sha256=hashes['SRanipal'], transport_sha256=hashes['ViveSR_Client']))
    if len({client['sdk_sha256'] for client in clients}) != 2:
        raise ValueError('Two distinct original SDKs are required')
    print(json.dumps(dict(scope='Synthetic camera and predictor outputs through public GetEyeData_v2. '
                          'Observation instants use a scripted 50 ms interval. Physical tracking remains unmeasured.',
                          linux_sdk_sha256=sha(args.linux_sdk), loopback_host_sha256=sha(host), windows_sdks=clients,
                          status_and_frame_sha256_all_clients=digest, sdk_reads_per_client=sum(
                              row['polls'] for row in results.values()), results_all_clients=results), indent=2))


if __name__ == '__main__':
    main()
