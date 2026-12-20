"""Manually measure both callback transports with six concurrent loopback subscribers."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import platform
import select
import socket
import struct
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleCommand
from test_hosted_eye import sample
from test_hosted_facial import raw_sample
from test_runtime_global_modules import WireClient
from test_rust_callback_hub import KINDS, read_payload, subscribe
from test_rust_hosted_eye_prediction import private_runtime


EYE = (11, 12, 14)
FACE = (9, 10, 15)
EYE_HZ, FACE_HZ = 120, 60
NANOSECOND = 1_000_000_000


def read_channel(kind, sock, last_sequence):
    observations = []
    received_bytes = 0
    error = None
    end_seen = False
    try:
        while not end_seen or select.select([sock], [], [], .1)[0]:
            payload = read_payload(sock)
            stamp = time.monotonic_ns()
            sequence, = struct.unpack_from('<i', payload, 20000 if kind == 11 else len(payload) - 8)
            observations.append((sequence, stamp, hashlib.sha256(payload).digest()))
            received_bytes += len(payload) + 8
            end_seen |= sequence == last_sequence
    except (EOFError, OSError, ValueError, struct.error, AssertionError) as exc:
        error = repr(exc)
    return observations, received_bytes, error


def read_all(pipe, ports, counts):
    """A separate process isolates reader I/O and hashing from the host CPU clock."""
    with pipe, ExitStack() as resources:
        try:
            peers = {}
            for kind, port in ports.items():
                peer = resources.enter_context(socket.create_connection(('127.0.0.1', port), timeout=5))
                subscribe(peer)
                peers[kind] = peer
            with ThreadPoolExecutor(max_workers=len(ports)) as workers:
                jobs = {kind: workers.submit(read_channel, kind, peer, counts[kind])
                        for kind, peer in peers.items()}
                pipe.send('all subscriptions acknowledged')
                results = {kind: job.result() for kind, job in jobs.items()}
            pipe.send(results)
        except Exception as exc:
            pipe.send(f'Reader failed: {exc!r}')


def get_ports(wire):
    handles = {}
    if wire.register() != 0:
        raise RuntimeError('Could not register synthetic service client')
    for kind in KINDS:
        status, handle = wire.create(kind)
        if status or any(wire.command(cmd, handle) for cmd in (ModuleCommand.INITIALIZE, ModuleCommand.START)):
            raise RuntimeError(f'Could not start module {kind}')
        handles[kind] = handle
    for camera, predictor in ((9, 10), (9, 15), (11, 12), (11, 14)):
        if wire.request(16, handles[camera], handles[predictor], 1)[0] != 0:
            raise RuntimeError(f'Could not link modules {camera} and {predictor}')
    ports = {}
    for kind, handle in handles.items():
        status, record = wire.info(handle)
        if status:
            raise RuntimeError(f'GetModuleInfo({handle}) returned {status}')
        ports[kind], = struct.unpack_from('<H', record, 12)
    return ports


def rate(stamps):
    if len(stamps) >= 2 and stamps[-1] > stamps[0]:
        return round((len(stamps) - 1) * NANOSECOND / (stamps[-1] - stamps[0]), 3)
    return None


def p95(items):
    return sorted(items)[math.ceil(len(items) * .95) - 1] if items else None


def input_metrics(stamps, lateness, hz):
    return {
        'frames': len(stamps), 'target_hz': hz, 'actual_hz': rate(stamps),
        'p95_start_lateness_ms': round(p95(lateness) / 1e6, 3),
        'starts_at_least_one_interval_late': sum(delay * hz >= NANOSECOND for delay in lateness),
    }


def emit(runtime, seconds):
    counts = {kind: seconds * (EYE_HZ if kind in EYE else FACE_HZ) for kind in KINDS}
    expected = {kind: [] for kind in KINDS}
    starts = {'eye': [], 'facial': []}
    lateness = {'eye': [], 'facial': []}
    epoch = time.monotonic_ns()
    for tick in range(seconds * EYE_HZ):
        deadline = epoch + tick * NANOSECOND // EYE_HZ
        remaining = deadline - time.monotonic_ns()
        if remaining > 0:
            time.sleep(remaining / NANOSECOND)
        seq = tick + 1
        stamp = time.monotonic_ns()
        starts['eye'].append(stamp)
        lateness['eye'].append(max(0, stamp - deadline))
        eye_image = bytes([seq % 256]) * 20000
        raw_eye = (.95, .2 + (seq % 11) * .03, .2 + (seq % 7) * .05, .25, .6)
        runtime.eye.feed(sample(seq, x=(seq % 17) * .1), eye_image, raw_eye, sequence=seq,
                         timestamp_ms=tick * 1000 // EYE_HZ, gaze_time=1 + tick / EYE_HZ, published_ns=stamp)
        kinds = EYE
        if tick % 2 == 0:
            facial_seq = tick // 2 + 1
            facial_stamp = time.monotonic_ns()
            starts['facial'].append(facial_stamp)
            lateness['facial'].append(max(0, facial_stamp - deadline))
            image = bytes([facial_seq % 256]) * 320000
            runtime.facial.feed(image, raw_sample(facial_seq), timestamp_ms=tick * 1000 // EYE_HZ,
                                published_ns=facial_stamp)
            kinds += FACE
        for kind in kinds:
            engine = runtime.eye if kind in EYE else runtime.facial
            fields = engine.read(kind).fields
            # Hash each field directly, covering the full camera image and metadata.
            digest = hashlib.sha256()
            for field in fields:
                digest.update(field)
            expected[kind].append(digest.digest())
    if any(len(expected[kind]) != n for kind, n in counts.items()):
        raise AssertionError('Synthetic input count mismatch')
    metrics = {name: input_metrics(starts[name], lateness[name], hz)
               for name, hz in (('eye', EYE_HZ), ('facial', FACE_HZ))}
    return expected, metrics


def channel_metrics(expected, received):
    samples, size, error = received
    sequences = [seq for seq, _, _ in samples]
    counts = Counter(sequences)
    stamps = [stamp for _, stamp, _ in samples]
    gaps = [(end - start) / 1e6 for start, end in zip(stamps, stamps[1:])]
    missing = sum(seq not in counts for seq in range(1, len(expected) + 1))
    unexpected = sum(count for seq, count in counts.items() if not 1 <= seq <= len(expected))
    corrupt = sum(digest != expected[seq - 1] for seq, _, digest in samples if 1 <= seq <= len(expected))
    expected_hash = hashlib.sha256(b''.join(expected)).hexdigest()
    actual_hash = hashlib.sha256(b''.join(d for _, _, d in samples)).hexdigest()
    return {
        'expected': len(expected), 'received': len(samples), 'missing_sequences': missing,
        'unexpected_sequences': unexpected, 'duplicate_sequences': sum(n - 1 for n in counts.values()),
        'out_of_order_transitions': sum(a > b for a, b in zip(sequences, sequences[1:])),
        'payload_digest_mismatches': corrupt, 'wire_bytes_including_headers': size,
        'received_hz': rate(stamps),
        'p95_interarrival_ms': round(p95(gaps), 3) if gaps else None,
        'max_interarrival_ms': round(max(gaps), 3) if gaps else None,
        'expected_series_sha256': expected_hash, 'received_series_sha256': actual_hash,
        'exact_series_match': actual_hash == expected_hash and error is None, 'reader_error': error,
    }


def stop_reader(child):
    child.join(.5)
    if child.is_alive():
        child.terminate()
        child.join(2)
    if child.is_alive():
        child.kill()
        child.join()
    child.close()


def run(backend, seconds):
    with tempfile.TemporaryDirectory(prefix='srl-six-callbacks-') as name, ExitStack() as stack:
        stack.enter_context(private_runtime(Path(name)))
        stack.enter_context(patch.dict(os.environ, {
            'SRANIPAL_LINUX_' + key + '_NUMERICS': 'rust'
            for key in ('EYE', 'LIP', 'GAZE', 'TRACKING')
        }))
        runtime = SimpleNamespace()
        runtime.attach_hosted_eye = lambda engine: setattr(runtime, 'eye', engine)
        runtime.attach_hosted_facial = lambda engine: setattr(runtime, 'facial', engine)
        service = SimpleNamespace(runtime=runtime, state=SimpleNamespace(value='streaming'))
        host = RuntimeHost(service, module_types=KINDS, registry_backend='rust', callback_backend=backend)
        port, _ = host.start(0, 0)
        stack.callback(host.close)
        wire = WireClient(port, os.getpid())
        stack.callback(wire.close)
        ports = get_ports(wire)
        counts = {kind: seconds * (EYE_HZ if kind in EYE else FACE_HZ) for kind in ports}
        ctx = multiprocessing.get_context('spawn')
        read_end, write_end = ctx.Pipe(duplex=False)
        stack.callback(read_end.close)
        with write_end:
            child = ctx.Process(target=read_all, args=(write_end, ports, counts))
            child.start()
        stack.callback(stop_reader, child)
        if not read_end.poll(10):
            raise TimeoutError('Timed out waiting for six callback subscriptions')
        greeting = read_end.recv()
        if greeting != 'all subscriptions acknowledged':
            raise RuntimeError(greeting)

        wall_start, cpu_start = time.monotonic(), time.process_time()
        expected, inputs = emit(runtime, seconds)
        if not read_end.poll(8):
            raise TimeoutError('Callback readers did not drain after the final input')
        results = read_end.recv()
        cpu, wall = time.process_time() - cpu_start, time.monotonic() - wall_start
        if not isinstance(results, dict):
            raise RuntimeError(results)
        child.join(3)
        if child.exitcode != 0:
            raise RuntimeError(f'Callback reader exited with {child.exitcode}')
        return {
            'callback_backend': backend, 'input': inputs,
            'host_process_cpu_seconds': round(cpu, 4), 'cpu_window_wall_seconds': round(wall, 4),
            'host_cpu_percent_of_one_core': round(100 * cpu / wall, 1),
            'modules': {kind: channel_metrics(expected[kind], results[kind]) for kind in KINDS},
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=10, help='Paced input duration for each backend (default 10)')
    parser.add_argument('--rust-first', action='store_true', help='Run the Rust callback transport first')
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error('--seconds must be a positive integer')
    order = ('rust', 'python') if args.rust_first else ('python', 'rust')
    results = {backend: run(backend, args.seconds) for backend in order}
    identical_sources = all(results['python']['modules'][kind]['expected_series_sha256'] ==
                            results['rust']['modules'][kind]['expected_series_sha256'] for kind in KINDS)
    passed = identical_sources and all(module['exact_series_match'] for result in results.values()
                                       for module in result['modules'].values())
    print(json.dumps({
        'scope': 'Offline paced synthetic input to two cameras and four linked predictors. Six independent callback sockets in a separate reader process. No device, trained inference, original runtime or VR application runs.',
        'rate_method': 'Input rate uses first and last feed starts. Per-module rate and interarrival times use complete packet receipt on the client. These timings describe synthetic delivery.',
        'cpu_method': 'Host process CPU includes synthetic input generation, hosted processing, callback serving and reference hashing. Reader hashing runs in a separate process. The CPU window runs from the first feed through collection, including the 100 ms final reader drain.',
        'digest_method': 'Each packet payload is compared by SHA-256 with every field of its source snapshot in wire order. Series hashes cover the ordered sequence of binary frame digests.',
        'seconds_per_backend': args.seconds, 'order': order, 'registry_and_numerical_backends': 'rust',
        'architecture': platform.machine(), 'python': platform.python_version(),
        'openblas_num_threads': os.getenv('OPENBLAS_NUM_THREADS'), 'identical_source_series': identical_sources,
        'all_wire_series_matched': passed, 'results': results,
    }, indent=2))
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
