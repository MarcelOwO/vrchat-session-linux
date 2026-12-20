"""Run the production fixation reader with x64 Windows CPython and original SRanipal DLLs.

Use an isolated Linux loopback namespace with Wine and an available 8100/8101.
Supply the official python-3.12.10-embed-amd64.zip and both Windows SDK directories.
"""
from pathlib import Path
import sys


def windows_main():
    import ctypes
    import json
    import multiprocessing as mp
    import os
    import time
    import winreg
    from sranipal_linux.fixation_sdk import bounded_sdk_reader

    # Program location plus the standard master/alive values in the disposable
    # Wine prefix identify the loopback runtime for the unmodified Windows DLL.
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        with winreg.CreateKey(hive, r'Software\VIVE\SRWorks\SRanipal') as key:
            for name, value in (('ModuleFileName', str(Path(sys.executable).with_name('sr_runtime.exe'))), ('PortMaster', '8100'), ('PortAlive', '8101')):
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    config = Path(os.environ['APPDATA']).parent/'LocalLow'/'HTC Corporation'/'SR_Config'/'SRanipalConfig.ini'
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('[UserConfig]\nEnableEyeTracking=1\n', encoding='ascii')
    with bounded_sdk_reader(Path('SRanipal.dll').resolve()) as read:
        worker, = mp.active_children()
        print(json.dumps({'ready': True, 'parent_pid': os.getpid(), 'spawned_pid': worker.pid,
                          'implementation': sys.implementation.name, 'version': sys.version.split()[0],
                          'pointer_bytes': ctypes.sizeof(ctypes.c_void_p)}), flush=True)
        for command in sys.stdin:
            if command.strip() == 'release':
                break
            if command.strip() != 'read':
                raise ValueError(f'Unexpected command {command!r}')
            before = time.monotonic_ns()
            sample = read()
            after = time.monotonic_ns()
            if sample is None:
                print('null', flush=True)
                continue
            if not before <= sample.published_monotonic_ns <= after:
                raise ValueError('Worker poll-return clock is outside the Windows parent observation window')
            print(json.dumps({'identity': sample.identity, 'stamp_ns': sample.published_monotonic_ns,
                              'data': bytes(sample.data).hex()}), flush=True)
    print(json.dumps({'released': True, 'remaining_children': len(mp.active_children())}), flush=True)
    if input() != 'start-stalled-trial':
        raise ValueError('Expected another private SDK session')
    try:
        with bounded_sdk_reader(Path('SRanipal.dll').resolve(), timeout=8.) as read:
            print(json.dumps({'stall_worker': mp.active_children()[0].pid}), flush=True)
            if input() != 'block-getter':
                raise ValueError('Expected blocked read')
            read()
    except TimeoutError as error:
        if 'GetEyeData_v2 exceeded' not in str(error):
            raise
        print(json.dumps({'getter_timed_out': True, 'remaining_children': len(mp.active_children())}), flush=True)
    else:
        raise AssertionError('The blocked read did not time out')


def linux_main():
    import argparse
    from contextlib import ExitStack
    import hashlib
    import json
    import os
    import select
    import shutil
    import subprocess
    import tempfile
    import threading
    from types import SimpleNamespace
    from unittest.mock import patch
    import zipfile
    from sranipal_linux.frames import EyeDataV2
    from sranipal_linux.runtime_host import RuntimeHost
    from sranipal_linux.runtime_protocol import RuntimeRequestHeader
    from sranipal_linux.runtime_server import ContextRequests
    from verify_windows_fixation_excursions import GAINS, TARGETS, gaze_bytes, seeded, source, write_source

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('python_zip', type=Path)
    parser.add_argument('sdk_directories', type=Path, nargs=2)
    args = parser.parse_args()
    archive_hash = digest(args.python_zip)
    if archive_hash != '4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3':
        raise ValueError('Expected the official CPython 3.12.10 Windows x64 embeddable distribution')
    scenarios = []
    for sdk in args.sdk_directories:
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            with zipfile.ZipFile(args.python_zip) as archive:
                archive.extractall(root)
            # The SDK requires its registered runtime process to exist. An idle
            # CPython copy supplies the name, while the actual reader and its
            # child both run the normal, unmodified python.exe.
            shutil.copyfile(root/'python.exe', root/'sr_runtime.exe')
            shutil.copyfile(__file__, root/'fixation_trial.py')
            package = root/'sranipal_linux'
            package.mkdir()
            for name in ('__init__', 'frames', 'fixation_sdk'):
                shutil.copyfile(Path(__file__).resolve().parents[1]/'src'/'sranipal_linux'/f'{name}.py', package/f'{name}.py')
            for name in ('SRanipal', 'ViveSR_Client', 'nanomsg', 'libHTC_License', 'SRWorks_Log'):
                shutil.copyfile(sdk/(name+'.dll'), root/(name+'.dll'))
            env = dict(os.environ, WINEDEBUG='-all', WINEPREFIX=str(root/'prefix'))
            for var in ('DISPLAY', 'WAYLAND_DISPLAY'):
                env.pop(var, None)
            stack.callback(subprocess.run, ['wineserver', '-w'], env=env, timeout=15, check=True)
            stack.callback(subprocess.run, ['wineserver', '-k'], env=env, timeout=15, check=False)
            subprocess.run(['wineboot', '-i'], env=env, cwd=root, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90, check=True)
            frames = root/'frames'
            stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=str(frames)))
            host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), module_types=(11,12,14))
            calls = []
            block_getter, unblock_getter = threading.Event(), threading.Event()
            original = ContextRequests.handle
            def handle(context, packet):
                header = RuntimeRequestHeader.decode(packet[:14])
                calls.append((header.command, header.process_id))
                if header.command == 17 and block_getter.is_set():
                    unblock_getter.wait(20)
                return original(context, packet)
            stack.enter_context(patch.object(ContextRequests, 'handle', handle))
            host.start(8100, 8101)
            stack.callback(host.close)
            stack.callback(unblock_getter.set)
            sentinel = subprocess.Popen(['wine', 'sr_runtime.exe', '-u', '-c',
                                         "import sys; print('ready'); sys.stdin.buffer.read(1)"],
                                        cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            def stop_sentinel():
                sentinel.communicate(timeout=10)
            stack.callback(stop_sentinel)
            if not select.select([sentinel.stdout], [], [], 15)[0] or sentinel.stdout.readline().strip() != b'ready':
                raise RuntimeError('Registered test runtime process did not start')
            proc = subprocess.Popen(['wine', 'python.exe', '-u', 'fixation_trial.py'],
                                    cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
            def terminate():
                if proc.poll() is None:
                    proc.kill()
                proc.communicate(timeout=10)
            stack.callback(terminate)
            def reply():
                if not select.select([proc.stdout], [], [], 25)[0]:
                    raise TimeoutError('Timed out waiting for Windows CPython')
                line = proc.stdout.readline()
                if not line:
                    raise RuntimeError(f'Windows reader failed with {proc.wait(timeout=3)}: {proc.stderr.read()} requests={calls}')
                return json.loads(line)
            def ask(command):
                proc.stdin.write(command + '\n')
                proc.stdin.flush()
                return reply()
            with seeded(frames):
                startup = reply()
            pid = startup['spawned_pid']
            if not startup['ready'] or pid == startup['parent_pid'] or startup['pointer_bytes'] != 8:
                raise AssertionError('Expected a separate Windows x64 reader process')
            identities = []
            stamps = []
            for sequence in (17, 18, None, 21):
                if sequence is None:
                    (frames/'eye.frame').unlink()
                    if ask('read') is not None:
                        raise AssertionError('Missing source was reported as a valid sample')
                    continue
                frame = source(TARGETS[sequence % 5], GAINS['ideal'], sequence)
                write_source(frames, frame)
                reply_frame = ask('read')
                data = EyeDataV2.from_buffer_copy(bytes.fromhex(reply_frame['data']))
                if reply_frame['identity'] != [frame.frame_sequence, frame.timestamp] or gaze_bytes(data) != gaze_bytes(frame):
                    raise AssertionError('SDK frame identity, validity, origin or gaze changed across spawn')
                identities.append(reply_frame['identity'])
                stamps.append(reply_frame['stamp_ns'])
            read_end = len(calls)
            released = ask('release')
            if released != {'released': True, 'remaining_children': 0}:
                raise AssertionError('SDK worker failed to release or exit')
            worker_reads = sum(command == 17 and caller == pid for command, caller in calls)
            release_calls = [command for command, caller in calls[read_end:] if caller == pid]
            if worker_reads < 3 or 13 not in release_calls:
                raise AssertionError(f'Original SDK worker did not read and stop its tracker: {pid=} {calls=}')
            if sorted(set(stamps)) != stamps:
                raise AssertionError('Windows poll-return timestamps did not increase')
            with seeded(frames):
                stalled = ask('start-stalled-trial')['stall_worker']
            block_getter.set()
            try:
                timeout = ask('block-getter')
            finally:
                unblock_getter.set()
            if timeout != {'getter_timed_out': True, 'remaining_children': 0} or proc.wait(timeout=8):
                raise AssertionError('Blocked Windows worker did not report timeout and exit')
            if (17, stalled) not in calls:
                raise AssertionError('Windows worker never entered the original getter')
            scenarios.append(dict(sdk_sha256=digest(root/'SRanipal.dll'), client_sha256=digest(root/'ViveSR_Client.dll'),
                interpreter=startup['implementation']+' '+startup['version'], separate_windows_process=True,
                sdk_identities=identities, missing_returned_none=True, poll_timestamps_bracketed_and_increasing=True,
                sdk_worker_data_requests=worker_reads, post_read_worker_commands=release_calls,
                blocked_getter_timed_out_and_worker_reaped=True, **released))
    if len({s['sdk_sha256'] for s in scenarios}) != 2:
        raise ValueError('The comparison requires two different SRanipal.dll releases')
    print(json.dumps(dict(scope='Official Windows x64 CPython under Wine, private Linux loopback host and synthetic SDK frames. No physical input.',
        verifier='tests/verify_windows_cpython_fixation.py', sdk_reader_sha256=digest(
            Path(__file__).resolve().parents[1]/'src/sranipal_linux/fixation_sdk.py'),
        python_archive='python-3.12.10-embed-amd64.zip', python_zip_sha256=archive_hash, sdks=scenarios), indent=2))


if __name__ == '__main__':
    if sys.platform == 'win32':
        windows_main()
    else:
        linux_main()
