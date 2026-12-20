"""Compare original client module and context teardown against both Linux host backends."""
import argparse
import errno
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_server import ContextRequests
from sranipal_linux.runtime_tcp import RuntimeRequestChannel
from sranipal_linux.frames import EyeDataV2, publish
from standalone_host_process import standalone_host
from verify_windows_runtime_peer import build_probe


STEPS = (
    (1, 0), (10, 0), (10, 0), (14, 1021), (11, 0), (11, 0),
    (12, 0), (12, 0), (16, 0), (16, 0), (13, 0), (14, 0), (14, 0),
    (11, 0), (15, 0), (15, 1011), (2, 0),
)


def run_probe(root, env, backend, captured=None):
    service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
    host = RuntimeHost(service, module_types=(11, 14), registry_backend=backend,
                       callback_backend=backend, output_backend=backend, control_backend=backend,
                       transport_backend=backend)
    handle = ContextRequests.handle
    records = []
    owners = set()
    last_modules = []

    def trace(context, packet):
        pid, seq, command, module, destination, mode = struct.unpack_from('<IHHhhh', packet)
        if command == 2:
            last_modules.extend(sorted(host._module_registry.modules))
        reply = handle(context, packet)
        if captured is not None:
            captured.append((bytes(packet), bytes(reply)))
        owners.add(pid)
        arguments = ([module, destination, mode] if command == 16 else
                     [module] if 10 <= command <= 15 else [])
        records.append(dict(sequence=seq, command=command, arguments=arguments, reply_hex=reply.hex()))
        return reply

    try:
        for port in range(8100, 9000, 2):
            try:
                # The original client accepts four-digit service ports.
                master, alive = host.start(port, port + 1)
                break
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
        else:
            raise RuntimeError('No available reference port pair')
        with patch.object(ContextRequests, 'handle', trace), (root / f'{backend}-stderr.log').open('w+') as log:
            child = subprocess.run([root/'sr_runtime.exe', str(master), str(alive), '--module-lifecycle'],
                                   cwd=root, env=env, stdout=subprocess.PIPE, stderr=log, text=True, timeout=90)
            if child.returncode:
                log.seek(0)
                raise RuntimeError(f'Windows lifecycle probe exited {child.returncode}\n{child.stdout}\n{log.read()}')
        if len(owners) != 1 or 0 in owners:
            raise AssertionError(f'Expected one client process owner, received {owners}')
        states = [r['command'] for r in records]
        if states != [command for command, _ in STEPS]:
            raise AssertionError(f'Unexpected master commands {states}')
        for index, (record, (command, status)) in enumerate(zip(records, STEPS)):
            reply = bytes.fromhex(record['reply_hex'])
            if len(reply) != (10 if command == 10 else 6):
                raise AssertionError(f'Unexpected reply length at {record}')
            if struct.unpack_from('<Hi', reply) != (record['sequence'], status):
                raise AssertionError(f'Unexpected response at {record}')
            if index and record['sequence'] != ((records[index-1]['sequence'] + 1) & 0xffff):
                raise AssertionError(f'Unexpected sequence at {record}')
        if last_modules != [14] or host._module_registry.context_active or host._module_registry.modules:
            raise AssertionError(f'Explicit context destruction failed to clear live modules: {last_modules}')
        return dict(calls=[line for line in child.stdout.splitlines() if line.startswith('lifecycle ')],
                    wire=records, modules_before_context_destroy=last_modules)
    finally:
        host.close()


def standalone_probe(root, env, executable, captured, reference):
    """Run the unmodified client, then independently replay its captured wire messages."""
    stopping = threading.Event()
    frame = EyeDataV2()

    def keep_ready():
        while not stopping.wait(.1):
            publish(frame, root)

    publish(frame, root)
    with standalone_host(root, executable=executable, master_port=8100, alive_port=8101) as (_, ports):
        master, alive = ports
        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(keep_ready)
            try:
                child = subprocess.run([root/'sr_runtime.exe', str(master), str(alive), '--module-lifecycle'],
                                       cwd=root, env=env, capture_output=True, text=True, timeout=90)
                calls = [line for line in child.stdout.splitlines() if line.startswith('lifecycle ')]
                if child.returncode or calls != reference['calls']:
                    raise AssertionError(f'Standalone host lifecycle failed: {child.returncode}, {calls}, {child.stderr}')
                peer = RuntimeRequestChannel(master, 3)
                try:
                    for request, expected in captured:
                        peer.send_request(request)
                        reply = peer.receive_callback(time.monotonic()+3)
                        if reply != expected:
                            raise AssertionError(f'Standalone wire mismatch for {request.hex()}: {reply.hex()}')
                    # After the captured destroy, GetModuleInfo on the predictor
                    # left running by this client must report an inactive context.
                    seq = 499
                    info = struct.pack('<IHHhhh20x', 77, seq, 21, 1, 0, 0)
                    peer.send_request(info)
                    teardown = peer.receive_callback(time.monotonic()+3)
                    if teardown != struct.pack('<Hi20x', seq, -2):
                        raise AssertionError(f'Context still available after teardown: {teardown.hex()}')
                finally:
                    peer.close()
            finally:
                stopping.set()
                writer.result(timeout=3)
    return dict(host_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
                matched_original_client_calls=calls, exact_wire_replays=len(captured),
                module_info_after_context_destroy=-2)


def verify(directory, host_executable=None):
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=tmp):
        root = Path(tmp)
        hashes, env = build_probe(directory, root)
        try:
            captured = [] if host_executable else None
            reference = run_probe(root, env, 'python', captured)
            native = run_probe(root, env, 'rust')
            if native != reference:
                raise AssertionError(f'Original client lifecycle differs between host backends: {native} != {reference}')
            return dict(sdk_sha256=hashes['SRanipal'], client_sha256=hashes['ViveSR_Client'],
                        matched_backends=['python', 'rust'], **reference,
                        **({'standalone': standalone_probe(root, env, host_executable, captured, reference)}
                           if host_executable else {}))
        finally:
            subprocess.run(['wineserver', '-k'], env=env, timeout=15, check=False)
            subprocess.run(['wineserver', '-w'], env=env, timeout=15, check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sdk_directories', type=Path, nargs='+')
    parser.add_argument('--standalone-host', type=Path,
                        help='Also run and verify the native executable on private loopback ports 8100/8101')
    args = parser.parse_args()
    print(json.dumps({'source': 'Original client on an isolated loopback host with a simulated ready eye source.',
                      'trials': [verify(p, args.standalone_host) for p in args.sdk_directories]}, indent=2))
