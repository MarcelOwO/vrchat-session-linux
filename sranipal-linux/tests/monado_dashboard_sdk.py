"""First legacy SDK acquisition through Monado and the actual desktop console entry point."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from monado_overlay_scene import BUILD, HELPER, primary_state, wait_for
from sranipal_linux.calibration_dashboard import CLOSE_PANEL
from sranipal_linux.dashboard_settings import EyeSettings, EyeSettingsState
from sranipal_linux.dashboard_settings_view import CALIBRATE_NOW, CONSENT
from sranipal_linux.frames import EyeDataV2, publish


CLIENT = """
import ctypes as C, json, os
from sranipal_linux.frames import EyeData
sdk = C.CDLL(os.environ['SRANIPAL_LINUX_SDK_LIBRARY'])
frame, state = EyeData(), C.c_int32()
r = {'before_data':sdk.GetEyeData(C.byref(frame)), 'before_sequence':frame.frame_sequence}
r['initial'] = sdk.Initial(0,None)
if r['initial'] == 0:
    r['get_status'] = sdk.GetStatus(0,C.byref(state))
    r['status'] = state.value
    r['get_data'] = sdk.GetEyeData(C.byref(frame))
    r['sequence'] = frame.frame_sequence
    r['release'] = sdk.Release(0)
print(json.dumps(r),flush=True)
"""


def stop(process):
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2)


def helper_pids():
    pids = set()
    for process in Path('/proc').glob('[0-9]*'):
        try:
            if (process/'exe').samefile(HELPER):
                pids.add(int(process.name))
        except (FileNotFoundError, PermissionError):
            continue
    return pids


def verify_sdk_dashboard(remote, reference, colors, match_language):
    root = Path('/tmp/sdk-dashboard')
    root.mkdir(mode=0o700)
    env = dict(os.environ, SRANIPAL_LINUX_SDK_LIBRARY=str(BUILD/'libSRanipal.so'),
               SRANIPAL_LINUX_FRAME_DIR=str(root))
    # The SDK must find its packaged sibling when the checkout's bin directory
    # is absent from PATH. The active runtime manifest selects OpenXR.
    for name in ('SRANIPAL_LINUX_USER_CONFIG','SRANIPAL_LINUX_CALIBRATION_BACKEND'):
        env.pop(name,None)
    settings = EyeSettings.from_environment()
    if settings.path.exists():
        raise AssertionError('Expected a fresh isolated user profile')
    cli = '/project/.venv/bin/sranipal-linux-dashboard'
    primary = primary_state('Remote HMD')
    frame = EyeDataV2()
    frame.frame_sequence = 77
    done = threading.Event()

    def stream():
        while not done.is_set():
            publish(frame,root)
            done.wait(.04)

    def matches(reference_pixels):
        return all(abs(actual-ref) < max(20,ref*.12) for actual,ref in zip(colors(),reference_pixels))

    def click(hand,box,*,dashboard=False):
        left,top,right,bottom = box
        target = ((left+right)/2,(top+bottom)/2)
        for pressed in (False,True,False):
            remote.set(hand,target,pressed=pressed,dashboard=dashboard)
            time.sleep(.16)

    for hand in range(2):
        remote.set(hand,active=False)
    with ExitStack() as cleanup:
        writer = threading.Thread(target=stream)
        writer.start()
        cleanup.callback(writer.join)
        cleanup.callback(done.set)

        def spawn(label,args):
            stdout = cleanup.enter_context((root/(label+'.out')).open('w+'))
            stderr = cleanup.enter_context((root/(label+'.err')).open('w+'))
            proc = subprocess.Popen(args, env=env, stdout=stdout, stderr=stderr,
                                    stdin=subprocess.DEVNULL, start_new_session=True)
            cleanup.callback(stop,proc)
            return proc

        def result(label,proc):
            if proc.wait(timeout=6):
                raise RuntimeError((root/(label+'.err')).read_text()[-1000:])
            return json.loads((root/(label+'.out')).read_text())

        def ready(label,r):
            if (r['before_data']==0 or r['before_sequence']!=0 or
                    {k:v for k,v in r.items() if not k.startswith('before_')} !=
                    dict(initial=0,get_status=0,status=2,get_data=0,sequence=77,release=0)):
                raise AssertionError(f'{label}: {r}')

        owner = spawn('dashboard',[cli])
        wait_for(lambda:len(helper_pids())==1 and min(colors())>30, 'standalone dashboard rendered')
        original = helper_pids().pop()
        landing = colors()
        sdk = spawn('sdk',[sys.executable,'-c',CLIENT])
        wait_for(lambda:len(helper_pids())==2 and matches(reference['unchecked_ui_pixels']),
                 'SDK child replaced the existing dashboard with the unchecked agreement')
        agreement_match = wait_for(match_language, 'Japanese glyphs in both eyes of the SDK-spawned prompt')
        if sdk.poll() is not None or owner.poll() is not None or settings.path.exists():
            raise AssertionError('SDK or dashboard returned before consent')
        if primary_state('Remote HMD') != primary:
            raise AssertionError('Primary lost focus when the SDK displayed its prompt')
        pending = Path('/proc', str(sdk.pid), 'task', str(sdk.pid), 'children').read_text().split()
        if not any(b'--eye-agreement' in Path('/proc',pid,'cmdline').read_bytes().split(b'\0') for pid in pending):
            raise AssertionError('Missing actual SDK-spawned --eye-agreement child')

        competitor = spawn('competitor',[sys.executable,'-c',CLIENT])
        busy = result('competitor',competitor)
        if busy['initial'] != 1035 or busy['before_data'] == 0 or settings.path.exists():
            raise AssertionError(f'Competing SDK caller bypassed the pending opt-in: {busy}')
        click(0, CONSENT)
        wait_for(lambda:matches(reference['checked_ui_pixels']), 'SDK agreement visibly checked in both eyes')
        if settings.path.exists():
            raise AssertionError('SDK choice persisted before confirmation')
        click(1, CALIBRATE_NOW)
        first = result('sdk',sdk)
        ready('first client',first)
        if settings.read()!=EyeSettingsState(1,1,1):
            raise AssertionError(f'Invalid persisted eye settings: {settings.read()}')
        wait_for(lambda:helper_pids()=={original} and min(colors())>30,
                 'checked Calibrate returned to the original dashboard helper')
        if owner.poll() is not None or primary_state('Remote HMD') != primary:
            raise AssertionError('Dashboard or primary closed instead of regaining focus')
        def enabled_landing():
            counts = colors()
            # On resume the cached disabled texture may briefly be presented
            # before the dashboard reads the persisted settings and redraws.
            if all(now-old > 35 for now,old in zip(counts,landing)):
                return counts
            return None
        resumed = wait_for(enabled_landing,'both dashboard actions enabled after opt-in')
        second_client = spawn('subsequent',[sys.executable,'-c',CLIENT])
        second = result('subsequent',second_client)
        ready('subsequent client',second)
        if helper_pids()!={original}:
            raise AssertionError('Another agreement remained after reopening the accepted SDK')
        click(0, CLOSE_PANEL, dashboard=True)
        if owner.wait(timeout=6)!=0:
            raise AssertionError('Controller Close button did not exit the standalone dashboard')
        wait_for(lambda:not helper_pids(), 'dashboard helper teardown')
    if primary_state('Remote HMD') != primary:
        raise AssertionError('Foreground application lost its active session')
    return {'fresh_default_profile':True,'sdk_spawned_cli':'sranipal-linux-dashboard --eye-agreement',
            'runtime_selection':'automatic','sdk_lookup':'DLL-relative checkout console entry',
            'competing_initial':busy['initial'],'first_client':first,'subsequent_client':second,
            'japanese_link_pixel_match_by_eye':agreement_match[:2],
            'english_only_link_pixel_absence_by_eye':agreement_match[2:],
            'dashboard_pixels_disabled':landing,'dashboard_pixels_enabled':resumed,
            'consent_returned_to_original_dashboard':True,'controller_closed_dashboard':True,
            'post_teardown_primary_focused':True,'eye_frame_source':'synthetic frame 77'}
