"""Time the accepted SDK master transport with generated data on private loopback."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import socket
import statistics
import struct
import time
from types import SimpleNamespace

from sranipal_linux import rust_master_transport, runtime_server
from sranipal_linux.rust_library import default_library


REQ = bytes.fromhex('0053500000300000')
REP = bytes.fromhex('0053500000310000')
REQUEST = struct.pack('<IHHhhh', 43, 7, 11, 1, 0, 0)
CASES = [(6, 1200), (320000, 120), (2560000, 35)]
WARM = 5
PAIRS = 7


def receive(stream, output):
    view = memoryview(output)
    while view:
        received = stream.recv_into(view)
        if received == 0:
            raise EOFError('Short reply')
        view = view[received:]


def run(name, payload, count):
    server = {'python': runtime_server, 'rust': rust_master_transport}[name]
    requests = []
    for sequence in range(WARM + count):
        identity = struct.pack('>I', 0x80000000 | sequence)
        requests.append((struct.pack('>Q', len(REQUEST) + 4) + identity + REQUEST,
                         struct.pack('>Q', len(payload) + 4) + identity))
    dispatch_count = 0

    def reply(request):
        nonlocal dispatch_count
        if request != REQUEST:
            raise AssertionError('incorrect application request')
        dispatch_count += 1
        return payload

    with ThreadPoolExecutor(max_workers=1) as pool, socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        with socket.create_connection(listener.getsockname(), timeout=10) as client:
            accepted, _ = listener.accept()
            with accepted:
                worker = pool.submit(server.serve_context_connection, accepted, SimpleNamespace(handle=reply))
                try:
                    client.sendall(REQ)
                    hello = bytearray(8)
                    receive(client, hello)
                    if hello != REP:
                        raise AssertionError('Incorrect SDK reply handshake')
                    header, body = bytearray(12), bytearray(len(payload))
                    for i, (outgoing, expected_header) in enumerate(requests):
                        if i == WARM:
                            cpu_start = time.process_time_ns()
                            wall_start = time.monotonic_ns()
                        client.sendall(outgoing)
                        receive(client, header)
                        if header != expected_header:
                            raise AssertionError('Reply length or request identity changed')
                        receive(client, body)
                        if body != payload:
                            raise AssertionError('Reply payload changed')
                    wall_ns = time.monotonic_ns() - wall_start
                    cpu_ns = time.process_time_ns() - cpu_start
                    client.shutdown(socket.SHUT_WR)
                    worker.result(timeout=10)
                    if dispatch_count != len(requests):
                        raise AssertionError('Unexpected number of dispatched requests')
                    return {'wall_us_per_request': wall_ns / count / 1000,
                            'process_cpu_us_per_request': cpu_ns / count / 1000}
                finally:
                    accepted.shutdown(socket.SHUT_RDWR)


if __name__ == '__main__':
    report = {
        'scope': ('Established TCP peer with synthetic requests and replies. One client and one server '
                  'worker share a process using default TCP options. Timing starts after the handshake '
                  'and warmup and ends at the last reply. The client compares every echoed identity, '
                  'length and full payload.'),
        'python': platform.python_version(),
        'affinity': sorted(os.sched_getaffinity(0)),
        'library_sha256': hashlib.sha256(default_library().read_bytes()).hexdigest(),
        'script_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'warmup_requests': WARM,
        'pairs': PAIRS,
        'cases': [],
    }
    for size, count in CASES:
        if size == 6:
            payload = struct.pack('<Hi', 7, -2)
        else:
            payload = (bytes(range(256)) * (size // 256 + 1))[:size]
        records = []
        for pair in range(PAIRS):
            order = ('python', 'rust') if pair % 2 == 0 else ('rust', 'python')
            for name in order:
                records.append({'backend': name, **run(name, payload, count)})
        medians = {}
        for name in ('python', 'rust'):
            batches = [row for row in records if row['backend'] == name]
            medians[name] = {
                metric: statistics.median(row[metric] for row in batches)
                for metric in ('wall_us_per_request', 'process_cpu_us_per_request')
            }
        report['cases'].append({
            'reply_bytes': size,
            'payload_sha256': hashlib.sha256(payload).hexdigest(),
            'requests_per_batch': count,
            'records': records,
            'median': medians,
        })
    print(json.dumps(report, indent=2))
