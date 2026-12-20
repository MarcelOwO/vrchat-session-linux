"""Check the original Windows SDK against the native host and a simulated calibration device."""
import argparse
from contextlib import ExitStack, closing, contextmanager
import hashlib
import json
from pathlib import Path
import socketserver
import struct
import subprocess
import tempfile
import time
import unittest
from threading import Thread
from types import SimpleNamespace

from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_server import serve_context_connection
from sranipal_linux.runtime_tcp import RuntimeRequestChannel

from sranipal_linux.tobii_protocol import decode_service_message
from test_native_launch_calibration import SimulatedCalibrationTracker
from test_standalone_sdk_clients import DEFAULT_HOST, publish_pair, standalone_host
from verify_windows_standalone_eye_parameters import build_probe


@contextmanager
def observe_master(root, backend):
    """Forward every complete master request and record calls during public initialization."""
    during_public, camera_gets = [], []
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            with closing(RuntimeRequestChannel(backend, 3)) as upstream:
                def forward(packet):
                    command, module, parameter, form = struct.unpack_from('<4H', packet, 6)
                    before = (root / 'before-calibration-acquire').exists()
                    after = (root / 'after-calibration-acquire').exists()
                    upstream.send_request(packet)
                    response = upstream.receive_callback(time.monotonic() + 3)
                    if before and not after:
                        during_public.append([command, module, parameter, form])
                    if command == 19 and parameter == form == 4:
                        camera_gets.append(dict(during_public=before and not after,
                                                status=struct.unpack_from('<i', response, 2)[0]))
                    return response
                serve_context_connection(self.request, SimpleNamespace(handle=forward))
    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True
    with Server(('127.0.0.1', 8100), Handler) as server:
        runner = Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            yield during_public, camera_gets
        finally:
            server.shutdown()
            runner.join()


def verify(sdk_dir, host_kind):
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as owned:
        root = Path(tmp)
        hashes, env = build_probe(sdk_dir, root)
        directory = root / 'frames'
        tracker = SimulatedCalibrationTracker(unittest.TestCase())
        owned.enter_context(tracker.service)
        tracker.start()
        first = len(tracker.transport.writes)
        if host_kind == 'rust':
            _, (master, alive) = owned.enter_context(standalone_host(directory, alive_port=8101))
        else:
            directory.mkdir(mode=0o700)
            host = RuntimeHost(tracker.service, registry_backend='python', callback_backend='python',
                               output_backend='python', control_backend='python', transport_backend='python')
            owned.callback(host.close)
            host.start(0, 8101)
            master, alive = host.ports
        public_requests, camera_gets = owned.enter_context(observe_master(root, master))
        tracker.service.enable_calibration_api(directory=directory, no_local_profile=True)
        publish_pair(directory, 88, .5)
        args = [root / 'sr_runtime.exe', '8100', str(alive), '--device-calibration']
        try:
            with subprocess.Popen(args, cwd=root, env=env, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT) as peer:
                deadline = time.monotonic() + 80
                observed = []
                last = 0
                while peer.poll() is None:
                    if time.monotonic() >= deadline:
                        peer.kill()
                        raise TimeoutError('Windows SDK calibration capture timed out')
                    if time.monotonic() - last > .1:
                        publish_pair(directory, 88, .5)
                        last = time.monotonic()
                    tracker.step()
                    request = tracker.session.calibration.pending
                    if request is not None:
                        opcode = request.command.opcode
                        raw = 0x20000508 if opcode == 1031 and 1031 not in observed else 0
                        tracker.respond(opcode, status=raw)
                        observed.append(opcode)
                    time.sleep(.003)
                stdout, _ = peer.communicate()
                if peer.returncode:
                    raise AssertionError(f'Original SDK exited {peer.returncode}: {stdout}')
        finally:
            subprocess.run(['wineserver', '-k'], env=env, timeout=15, check=False)
            subprocess.run(['wineserver', '-w'], env=env, timeout=15, check=True)
        writes = tracker.transport.writes[first:]
        opcodes = [decode_service_message(wire[8:], backend='python').opcode for wire in writes]
        if opcodes != [1470, 1010, 1060, 1031, 1031, 1070, 1020]:
            raise AssertionError(opcodes)
        if tracker.session.calibration.state.value != 'idle':
            raise AssertionError(tracker.session.calibration.state)
        tracker.stop()
        for marker in ('before-calibration-acquire', 'after-calibration-acquire'):
            if not (root / marker).is_file():
                raise AssertionError(f'Missing Windows acquire boundary {marker}')
        if public_requests or camera_gets != [dict(during_public=False, status=0)]:
            raise AssertionError((public_requests, camera_gets))
        return dict(host=host_kind, master_requests_during_public_acquire=public_requests,
                    calibration_get_property_responses=camera_gets, sdk_sha256=hashes['SRanipal'], client_sha256=hashes['ViveSR_Client'],
                    transfers=opcodes, transfer_sha256=hashlib.sha256(b''.join(writes)).hexdigest(),
                    log=[line for line in stdout.splitlines() if line.startswith('device calibration ')])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sdk_directories', nargs='+', type=Path)
    args = parser.parse_args()
    print(json.dumps(dict(host_sha256=hashlib.sha256(DEFAULT_HOST.read_bytes()).hexdigest(),
                          trials=[verify(d.resolve(), host) for d in args.sdk_directories
                                  for host in ('rust', 'python')]), indent=2))
