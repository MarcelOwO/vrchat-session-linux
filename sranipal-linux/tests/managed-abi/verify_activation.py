"""Exercise the compiled VRCFT module and Linux SDK with simulated user-service activation."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.frames import EyeDataV2, LipWire, publish
from sranipal_linux.runtime_host import RuntimeHost


def verify(module, application):
    project = Path(__file__).with_name('ManagedAbi.csproj')
    with tempfile.TemporaryDirectory(prefix='sranipal-managed-') as tmp:
        root = Path(tmp)
        systemctl = root/'systemctl'
        systemctl.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SRANIPAL_TEST_ACTIVATION_DIRECTORY/requests"\n')
        systemctl.chmod(0o700)
        env = {k:v for k,v in os.environ.items() if not k.startswith('SRANIPAL_')}
        env.update(PATH=tmp+os.pathsep+env['PATH'], SRANIPAL_TEST_ACTIVATION_DIRECTORY=tmp,
                   SRANIPAL_LINUX_USER_CONFIG=str(Path(__file__).resolve().parents[1] /
                                                  'fixtures/enrolled/sranipal-linux/SRanipalConfig.ini'),
                   SRANIPAL_LINUX_FRAME_DIR=tmp, SRANIPAL_LINUX_HID_NODE='frame')
        state = SimpleNamespace(state=SimpleNamespace(value='streaming'))
        hosts = {'eye':RuntimeHost(state, external_face=True, announce=True),
                 'lip':RuntimeHost(state, module_types=(9,10,15), announce=True)}
        eye = EyeDataV2()
        eye.verbose.left.validity = 31
        eye.verbose.left.openness = .8125
        eye.verbose.left.direction.x = .25
        lip = LipWire()
        lip.weights[0] = .4375
        command = ['dotnet','run','--no-restore','--project',str(project),'--',
                   str(module.resolve()),str(application.resolve()),'--bridge']
        requests = root/'requests'
        expected = {k:f'--user --no-block --no-ask-password start sranipal-linux-{k}.service' for k in hosts}
        with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=tmp), subprocess.Popen(command, env=env) as client:
            deadline = time.monotonic()+60
            try:
                while client.poll() is None:
                    if time.monotonic()>deadline:
                        raise TimeoutError('Managed activation test exceeded deadline')
                    lines = requests.read_text().splitlines() if requests.exists() else []
                    if len(lines) != len(set(lines)) or not set(lines).issubset(expected.values()):
                        raise RuntimeError(f'Unexpected service requests: {lines}')
                    for kind,frame in (('eye',eye),('lip',lip)):
                        if expected[kind] in lines:
                            if kind=='lip' and (root/'pause-lip').exists():
                                (root/'lip.frame').unlink(missing_ok=True)
                                continue
                            if kind=='eye' and (root/'change-eye').exists():
                                eye.verbose.left.openness=.3125
                            if kind!='eye' or not (root/'pause-first-eye').exists():
                                publish(frame)
                            if hosts[kind].ports is None:
                                hosts[kind].start(0,0)
                    time.sleep(.01)
                if client.returncode or not requests.exists() or sorted(requests.read_text().splitlines())!=sorted(expected.values()):
                    raise RuntimeError(f'Module activation failed (process status {client.returncode})')
            finally:
                if client.poll() is None:
                    client.kill()
                    client.wait()
                for host in hosts.values():
                    host.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('module',type=Path)
    parser.add_argument('application',type=Path)
    args=parser.parse_args()
    verify(args.module,args.application)
