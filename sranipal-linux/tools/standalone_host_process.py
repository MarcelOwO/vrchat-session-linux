"""Run the standalone Rust SDK host for a bounded offline client comparison."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import subprocess
import tempfile


PROJECT = Path(__file__).resolve().parents[1]
DEFAULT_HOST = PROJECT / 'rust/target/release/sranipal-host'
ENROLLED_CONFIG = PROJECT / 'tests/fixtures/enrolled/sranipal-linux/SRanipalConfig.ini'


@contextmanager
def standalone_host(directory, *, executable=DEFAULT_HOST, master_port=0, alive_port=0,
                    producer_args=(), user_config=ENROLLED_CONFIG):
    command = [executable, '--frame-dir', directory, '--master-port', str(master_port),
               '--alive-port', str(alive_port), *producer_args]
    # The supervised tracker processes can write independent diagnostic reports.
    with tempfile.TemporaryFile(mode='w+') as log, subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log, text=True,
            env=dict(os.environ, SRANIPAL_LINUX_USER_CONFIG=str(user_config))) as host:
        try:
            if not select.select([host.stdout], [], [], 8)[0]:
                raise TimeoutError('Standalone SDK host did not announce its ports')
            line = host.stdout.readline()
            if not line:
                host.wait(timeout=3)
                log.seek(0)
                raise RuntimeError(f'Standalone SDK host exited {host.returncode}: {log.read().strip()}')
            ready = json.loads(line)
            ports = ready['master_port'], ready['alive_port']
            if ports[0] == ports[1] or any(type(p) is not int or not 0 < p <= 65535 for p in ports):
                raise ValueError(f'Invalid native SDK host announcement {ready!r}')
            yield host, ports
        finally:
            if host.poll() is None:
                host.terminate()
            try:
                host.wait(timeout=5)
            except subprocess.TimeoutExpired:
                host.kill()
                host.wait()
                raise
        if host.returncode:
            log.seek(0)
            raise RuntimeError(f'Standalone SDK host exited {host.returncode}: {log.read().strip()}')
