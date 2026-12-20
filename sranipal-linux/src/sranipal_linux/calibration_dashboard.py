"""VR dashboard for starting calibration and testing measured gaze on Linux."""
import argparse
import configparser
import ctypes as C
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tempfile
import time

from .calibration_backend import default_openvr_library, presentation_backend
from .calibration_log import dashboard_calibration, last_calibration
from .dashboard_locale import localized_calibration_age
from .frames import EyeDataV2
from .openvr_calibration_presenter import Matrix34, OpenVROverlayError
from .dashboard_gaze import dashboard_local_ray, unity_unit_direction
from .dashboard_pose import dashboard_world_ray
from .dashboard_settings import EyeSettings
from .dashboard_settings_view import (
    LANDING_CALIBRATE as CALIBRATE, LANDING_TEST as TEST, draw_button, panel_labels, render_settings, settings_action,
)
from .dashboard_text import draw_text

KEY = b'vive.pro.eye.calibration.dashboard'
TITLE = b'VIVE Pro Eye Calibration Dashboard'
# Same aspect as Dashboard_RT (1600 × 1080). The world-space dashboard camera
# sees 1 metre vertically and its canvas scale is 0.01 metres per unit.
WIDTH, HEIGHT = 720, 486
OVERLAY_WIDTH_METERS = 2.5
PIXELS_PER_CANVAS_UNIT = HEIGHT / 100
BACK = (270, 348, 450, 406)
CLOSE_PANEL = (552, 32, 678, 87)
# RectTransforms under Evaluation_Page/Dots on the 160 x 108 dashboard canvas.
EVALUATION_DOTS = ((-38.1,13.2), (-18.5,24.9), (3.1,20.8), (25.,29.), (38.4,9.9),
                   (40.,-16.9), (18.5,-26.9), (-15.4,-18.7), (-36.6,-26.4))
TARGETS = tuple((WIDTH/2 + x*PIXELS_PER_CANVAS_UNIT, HEIGHT/2 - y*PIXELS_PER_CANVAS_UNIT)
                for x, y in EVALUATION_DOTS)
# The transparent 18-unit child Image resolves to the enclosing EyeUI button.
TARGET_HIT_HALF = 18 * .8 / 2 * PIXELS_PER_CANVAS_UNIT
# The sprite alpha spans 55 × 54 pixels of its 119 × 118 source rect.
DOT_RADII = tuple(round(4 * PIXELS_PER_CANVAS_UNIT * fraction)
                  for fraction in (55/119, 54/118))
# Evaluation_Page/Close_Button is 110 × 34 units with local scale .15.
EVALUATION_CLOSE = tuple(round(pixel) for pixel in (
    WIDTH/2 - 8.25*PIXELS_PER_CANVAS_UNIT, HEIGHT/2 + (10.7-2.55)*PIXELS_PER_CANVAS_UNIT,
    WIDTH/2 + 8.25*PIXELS_PER_CANVAS_UNIT, HEIGHT/2 + (10.7+2.55)*PIXELS_PER_CANVAS_UNIT))
DOT_NORMAL, DOT_HOVER = (60,73,92,255), (86,217,246,255)

_handle = C.c_uint64
_vec2 = C.c_float * 2
_vec3 = C.c_float * 3


class _Event(C.Structure):
    # Linux's OpenVR ABI packs VREvent_t at four-byte alignment.
    _layout_ = 'ms'
    _pack_ = 4
    _fields_ = [('kind', C.c_uint32), ('device', C.c_uint32), ('age', C.c_float),
                ('data', C.c_ubyte * 48)]


class _Mouse(C.Structure):
    _fields_ = [('x', C.c_float), ('y', C.c_float), ('button', C.c_uint32), ('cursor', C.c_uint32)]


class _Pose(C.Structure):
    _fields_ = [('matrix', Matrix34), ('velocity', _vec3), ('angular_velocity', _vec3),
                ('result', C.c_int32), ('valid', C.c_bool), ('connected', C.c_bool)]


class _Ray(C.Structure):
    _fields_ = [('origin', _vec3), ('direction', _vec3), ('space', C.c_int32)]


class _Hit(C.Structure):
    _fields_ = [('point', _vec3), ('normal', _vec3), ('uv', _vec2), ('distance', C.c_float)]


def gaze_ray(eye, matrix, space):
    """DashboardGazeVisualizer's combined ray expressed in OpenVR tracking space."""
    ray = dashboard_local_ray(eye)
    if ray is None:
        return None
    origin, direction = dashboard_world_ray(matrix.m, *ray)
    world_direction = unity_unit_direction(direction)
    if world_direction is None:
        return None
    return _Ray(_vec3(*origin), _vec3(*world_direction), space)


class OpenVR:
    def __init__(self, library, app_type):
        self.lib = C.CDLL(library) if isinstance(library, str) else library
        init = self.lib.VR_InitInternal
        init.argtypes = [C.POINTER(C.c_int32), C.c_int32]
        init.restype = C.c_uint32
        self.lib.VR_GetGenericInterface.argtypes = [C.c_char_p, C.POINTER(C.c_int32)]
        self.lib.VR_GetGenericInterface.restype = C.c_void_p
        self.lib.VR_ShutdownInternal.argtypes = []
        self.lib.VR_ShutdownInternal.restype = None
        error = C.c_int32()
        init(C.byref(error), app_type)
        if error.value:
            raise OpenVROverlayError(f'OpenVR initialization failed ({error.value})')
        self.tables = {}

    def function(self, version, index, result, *params):
        if version not in self.tables:
            error = C.c_int32()
            ptr = self.lib.VR_GetGenericInterface(b'FnTable:' + version, C.byref(error))
            if not ptr or error.value:
                raise OpenVROverlayError(f'{version.decode()} unavailable ({error.value})')
            self.tables[version] = C.cast(ptr, C.POINTER(C.c_void_p))
        ptr = self.tables[version][index]
        if not ptr:
            raise OpenVROverlayError(f'Missing {version.decode()} slot {index}')
        return C.CFUNCTYPE(result, *params)(ptr)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.lib.VR_ShutdownInternal()


def _check(operation, value):
    if value:
        raise OpenVROverlayError(f'{operation} failed (OpenVR {value})')


def _default_sdk_library():
    override = os.environ.get('SRANIPAL_LINUX_SDK_LIBRARY')
    if override is not None:
        return override
    source = Path(__file__).resolve().parent.parent
    if source.name == 'src':
        local = source.parent / 'build/native/libSRanipal.so'
        if local.is_file():
            return str(local)
    return 'libSRanipal.so'


def _manifest_path():
    base = Path(os.environ.get('XDG_DATA_HOME', ''))
    if not base.is_absolute():
        base = Path.home()/'.local/share'
    return base/'sranipal-linux'/'dashboard.vrmanifest'


def register(vr, *, binary, path, remove=False, library=None, sdk_library=None, backend=None):
    app = b'IVRApplications_008'
    if remove:
        unregister = vr.function(app, 1, C.c_int32, C.c_char_p)
        _check('RemoveApplicationManifest', unregister(os.fsencode(path)))
        path.unlink(missing_ok=True)
        return
    if not binary or not os.access(binary, os.X_OK) or not Path(binary).is_file():
        raise ValueError('Install sranipal-linux-dashboard before registering it with SteamVR')
    document = {'source':'builtin','applications':[{
        'app_key':KEY.decode(), 'launch_type':'binary', 'binary_path_linux':str(Path(binary).absolute()),
        'is_dashboard_overlay':True, 'strings':{'en_us':{'name':TITLE.decode()}}}]}
    arguments = ['--backend', backend] if backend else []
    for flag, value, default in (('--library', library, 'libopenvr_api.so'),
                                 ('--sdk-library', sdk_library, 'libSRanipal.so')):
        if value and value != default:
            arguments.extend((flag, str(Path(value).absolute()) if '/' in value else value))
    if arguments:
        document['applications'][0]['arguments'] = shlex.join(arguments)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(document, stream)
            stream.flush()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    add = vr.function(app, 0, C.c_int32, C.c_char_p, C.c_bool)
    _check('AddApplicationManifest', add(os.fsencode(path), False))
    auto = vr.function(app, 17, C.c_int32, C.c_char_p, C.c_bool)
    _check('SetApplicationAutoLaunch', auto(KEY, True))
    if not vr.function(app, 12, C.c_uint32, C.c_char_p)(KEY):
        _check('LaunchDashboardOverlay', vr.function(app, 9, C.c_int32, C.c_char_p)(KEY))


class DashboardOverlay:
    def __init__(self, vr, cleanup):
        overlay = b'IVROverlay_028'
        def fn(index, result, *params):
            return vr.function(overlay, index, result, *params)
        create = fn(67, C.c_int32, C.c_char_p, C.c_char_p, C.POINTER(_handle), C.POINTER(_handle))
        destroy = fn(3, C.c_int32, _handle)
        self.handle, self.thumb = _handle(), _handle()
        _check('CreateDashboardOverlay', create(KEY, TITLE, C.byref(self.handle), C.byref(self.thumb)))
        # The dashboard thumbnail belongs to the main overlay.
        cleanup.callback(destroy, self.handle)
        _check('SetOverlayWidthInMeters', fn(22, C.c_int32, _handle, C.c_float)(self.handle, OVERLAY_WIDTH_METERS))
        _check('SetOverlayMouseScale', fn(52, C.c_int32, _handle, C.POINTER(_vec2))(
            self.handle, C.byref(_vec2(WIDTH, HEIGHT))))
        _check('SetOverlayInputMethod', fn(50, C.c_int32, _handle, C.c_int32)(self.handle, 1))
        self.set_raw = fn(62, C.c_int32, _handle, C.c_void_p, C.c_uint32, C.c_uint32, C.c_uint32)
        self.event = fn(48, C.c_bool, _handle, C.POINTER(_Event), C.c_uint32)
        self.visible = fn(68, C.c_bool)
        self.intersection = fn(53, C.c_bool, _handle, C.POINTER(_Ray), C.POINTER(_Hit))
        self.tracking_space = vr.function(b'IVRCompositor_029', 1, C.c_int32)
        self.pose = vr.function(b'IVRCompositor_029', 4, C.c_int32, C.c_uint32, C.POINTER(_Pose), C.POINTER(_Pose))
        self.system_event = vr.function(b'IVRSystem_026', 30, C.c_bool, C.POINTER(_Event), C.c_uint32)
        self.quit = vr.function(b'IVRSystem_026', 47, None)
        self.show = fn(72, None, C.c_char_p)

    def events(self):
        ev = _Event()
        while self.system_event(C.byref(ev), C.sizeof(ev)):
            if ev.kind == 700:
                yield 'quit', None
                return
        while self.event(self.handle, C.byref(ev), C.sizeof(ev)):
            if ev.kind == 700:
                yield 'quit', None
                return
            if ev.kind in (301,302):
                mouse = _Mouse.from_buffer_copy(ev.data)
                if mouse.button == 1:
                    event_type = 'down' if ev.kind == 301 else 'up'
                    yield event_type, (mouse.x, HEIGHT - mouse.y), mouse.cursor
            elif ev.kind in (501,503):
                yield 'hidden', None

    def texture(self, array, *, thumbnail=False):
        h,w,channels = array.shape
        _check('SetOverlayRaw', self.set_raw(self.thumb if thumbnail else self.handle,
                                             array.ctypes.data, w, h, channels))

    def gaze(self, eye):
        pose = _Pose()
        if self.pose(0, C.byref(pose), None) or not pose.valid or not pose.connected:
            return None
        ray = gaze_ray(eye, pose.matrix, self.tracking_space())
        if ray is None:
            return None
        hit = _Hit()
        if self.intersection(self.handle, C.byref(ray), C.byref(hit)):
            u, v = hit.uv
            if 0 <= u <= 1 and 0 <= v <= 1:
                # The original passes height*(1-v) to Unity's bottom-origin
                # screen raycast. Our rendered array has its origin at the top.
                return u*WIDTH, v*HEIGHT
        return None


def _evaluation_target(point):
    x, y = point
    for i, (cx, cy) in enumerate(TARGETS):
        if abs(x-cx) <= TARGET_HIT_HALF and abs(y-cy) <= TARGET_HIT_HALF:
            return i
    return None


def _landing_button(point, enabled=True, standalone=False):
    if standalone:
        left, top, right, bottom = CLOSE_PANEL
        if left <= point[0] < right and top <= point[1] < bottom:
            return 'close'
    switch = settings_action('landing', point)
    if switch or not enabled:
        return switch
    x,y = point
    for action, (l,t,r,b) in (('calibrate',CALIBRATE),('test',TEST)):
        if l <= x < r and t <= y < b:
            return action
    return None


class EyeSDK:
    def __init__(self, path):
        self.sdk = C.CDLL(path)
        self.sdk.Initial.argtypes = [C.c_int32, C.c_void_p]
        self.sdk.Initial.restype = C.c_int32
        self.sdk.Release.argtypes = [C.c_int32]
        self.sdk.Release.restype = C.c_int32
        self.sdk.GetEyeData_v2.argtypes = [C.POINTER(EyeDataV2)]
        self.sdk.GetEyeData_v2.restype = C.c_int32
        self.sdk.LaunchEyeCalibration.argtypes = [C.c_void_p]
        self.sdk.LaunchEyeCalibration.restype = C.c_int32
        self.active = False
        self._reconnect = None
        self._retry_after = None

    def _finish_reconnect(self):
        attempt = self._reconnect
        self._reconnect = None
        status = attempt.result()
        self.active = status == 0
        return status

    def start(self):
        if self._reconnect is not None:
            return self._finish_reconnect()
        if self.active:
            return 0
        code = self.sdk.Initial(2, None)
        self.active = code == 0
        return code

    def stop(self):
        if self._reconnect is not None:
            if self._reconnect.cancel():
                self._reconnect = None
            else:
                self._finish_reconnect()
        self._retry_after = None
        if self.active:
            self.sdk.Release(2)
            self.active = False

    def gaze(self, overlay, *, executor=None, clock=time.monotonic):
        if self._reconnect is not None:
            if not self._reconnect.done():
                return None
            self._finish_reconnect()
            self._retry_after = clock() + 1.
        if not self.active:
            if executor is not None and self._retry_after is not None and clock() >= self._retry_after:
                self._reconnect = executor.submit(self.sdk.Initial, 2, None)
            return None
        frame = EyeDataV2()
        status = self.sdk.GetEyeData_v2(C.byref(frame))
        if status == 0:
            return overlay.gaze(frame.verbose.combined.eye)
        if status == -2:  # NOT_INITIAL: the SDK retired this host's registration.
            self.active = False
            self._retry_after = clock()
        return None

    def calibrate(self):
        return self.sdk.LaunchEyeCalibration(None)


def _render(page, info='', target=None, enabled=True, standalone=False, *, locale=None, labels=None):
    import cv2
    import numpy as np
    if page == 'thumbnail':
        image = np.full((128,128,4), (29,37,47,255), dtype=np.uint8)
        cv2.ellipse(image,(64,64),(45,28),0,0,360,(220,232,244,255),4)
        cv2.circle(image,(64,64),12,(110,204,212,255),-1)
        return image
    image = np.full((HEIGHT,WIDTH,4), (29,37,47,255), dtype=np.uint8)
    locale, labels = panel_labels(locale, labels)
    lang = locale.resource
    if page != 'evaluation':
        draw_text(image, 'VIVE Pro Eye', (59,20,540,86), locale=lang, size=35, bold=True)
    if page == 'evaluation':
        draw_text(image, labels['look_at_targets'], (59,14,658,81), locale=lang, size=22)
        for i, (x,y) in enumerate(TARGETS):
            cv2.ellipse(image, (round(x), round(y)), DOT_RADII, 0, 0, 360,
                        DOT_HOVER if i == target else DOT_NORMAL, -1, cv2.LINE_AA)
        draw_button(image, EVALUATION_CLOSE, labels['close'], lang, size=16)
    elif page == 'waiting':
        draw_text(image, labels['waiting'], (60,100,660,213), locale=lang)
        draw_button(image, BACK, labels['cancel'], lang)
    elif page == 'running':
        draw_text(image, labels['running'], (60,100,660,213), locale=lang)
    else:
        if info:
            draw_text(image, info[:1024], (60,94,660,213), locale=lang, elide=True)
        render_settings(image, 'landing', checked=enabled, locale=locale, labels=labels)
        if standalone:
            draw_button(image, CLOSE_PANEL, labels['close'], lang)
    return image


class EyeTrackingSwitch:
    def __init__(self, settings, launch):
        self.settings = settings
        self.launch = launch
        self.child = None

    def poll(self):
        if self.child is not None:
            code = self.child.poll()
            if code is not None:
                self.child = None
                # Later without opting in returns the low byte of 1034 on POSIX.
                if code not in (0, 1034 & 255, 2005 & 255):
                    raise RuntimeError(f'Eye tracking setup exited with status {code}.')
        return self.settings.read().enabled == 1

    def click(self):
        state = self.settings.read()
        if state.enabled == 1:
            return self.settings.update(enabled=False).enabled == 1
        if state.accepted != 0:
            return self.settings.update(enabled=True).enabled == 1
        if self.child is None or self.child.poll() is not None:
            self.child = self.launch()
        return False


def _launch_dashboard(backend, library, sdk_library, *, agreement=False):
    args = [sys.executable, '-m', 'sranipal_linux.calibration_dashboard', '--backend', backend,
            '--sdk-library', sdk_library]
    if backend == 'openvr':
        args.extend(('--library', library))
    if agreement:
        return subprocess.Popen([*args, '--eye-agreement'], stdin=subprocess.DEVNULL)
    # A dashboard opened by an SDK prompt outlives the SDK client. Keep a
    # terminal's diagnostics, but do not hold an app's capture pipes open.
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=None if os.isatty(2) else subprocess.DEVNULL,
                            start_new_session=True)


def run(overlay, sdk, *, switch=None, session=None, clock=time.monotonic, sleep=time.sleep, history=last_calibration, now=datetime.now, locale=None):
    locale, labels = panel_labels(locale)
    if switch is None:
        library = os.environ.get('SRANIPAL_LINUX_OPENVR_LIBRARY', 'libopenvr_api.so')
        backend = 'openxr' if session is not None else 'openvr'
        sdk_path = _default_sdk_library()
        switch = EyeTrackingSwitch(EyeSettings.from_environment(),
                                   lambda: _launch_dashboard(backend, library, sdk_path, agreement=True))
    overlay.texture(_render('thumbnail'), thumbnail=True)
    page, pressed, detail, shown = 'landing', {}, '', None
    suspended = False
    target = None
    pending = None
    last_read = float('-inf')
    age = ''
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        while True:
            try:
                enabled = switch.poll()
            except (OSError, ValueError, RuntimeError) as error:
                enabled = False
                detail = labels['setup_error'].format(error=error)
            if session is not None and page != 'running':
                # An SDK client can launch its own consent dialog at any time.
                # Release our foreground lock only after our layers are hidden.
                if switch.child is not None or not session.offer_panel():
                    if not suspended:
                        overlay.hide()
                        pressed.clear()
                        suspended = True
                    session.release_panel()
                    sleep(1/30)
                    continue
                if session.focus_requested() or suspended:
                    overlay.show(KEY)
                suspended = False
            for event, point, *pointer in overlay.events():
                hand = pointer[0] if pointer else 0
                if event == 'quit':
                    overlay.quit()
                    return
                if event == 'hidden':
                    pressed.clear()
                    if page == 'evaluation':
                        sdk.stop()
                        page = 'landing'
                    continue
                if event == 'cancel':
                    pressed.pop(hand, None)
                    continue
                if page == 'landing':
                    action = _landing_button(point, enabled, session is not None)
                elif page in ('evaluation','waiting'):
                    x,y = point
                    l,t,r,b = EVALUATION_CLOSE if page == 'evaluation' else BACK
                    action = 'back' if l <= x < r and t <= y < b else None
                else:
                    action = None
                if event == 'down':
                    pressed[hand] = action
                elif event == 'up':
                    previous = pressed.pop(hand, None)
                    if action is not None and action == previous:
                        pressed.clear()
                        if action == 'close':
                            return
                        if action == 'toggle':
                            try:
                                enabled = switch.click()
                                detail = ''
                                if session is not None and switch.child is not None:
                                    break
                            except (OSError, ValueError) as error:
                                detail = labels['setup_error'].format(error=error)
                        elif action == 'back':
                            page, detail = 'landing', ''
                            sdk.stop()
                        elif action == 'test':
                            status = sdk.start()
                            if status == 0:
                                page = 'evaluation'
                            else:
                                detail = labels['eye_error'].format(status=status)
                        elif action == 'calibrate':
                            page, detail = 'waiting',''
                            if session is not None:
                                overlay.hide()
                            break
            visible = overlay.visible()
            if not enabled and page in ('evaluation', 'waiting'):
                sdk.stop()
                page = 'landing'
            if page == 'waiting' and not visible:
                status = sdk.start()
                if status:
                    detail, page = labels['eye_error'].format(status=status), 'landing'
                    overlay.show(KEY)
                else:
                    pending = executor.submit(dashboard_calibration, sdk.calibrate)
                    page = 'running'
            if pending is not None and pending.done():
                status, succeeded = pending.result()
                pending = None
                if succeeded is True or (succeeded is None and status == 0):
                    page, detail = 'evaluation', ''
                else:
                    sdk.stop()
                    page = 'landing'
                    detail = labels['calibration_result'].format(status=status) if status else ''
                last_read = float('-inf')
                overlay.show(KEY)
            if page != 'evaluation':
                target = None
            elif visible:
                point = sdk.gaze(overlay, executor=executor, clock=clock)
                # A missed intersection sends no Unity pointer event. A valid
                # intersection in empty space sends an exit to the old button.
                if point is not None:
                    target = _evaluation_target(point)
            if page == 'landing' and clock()-last_read >= 1:
                last_read = clock()
                try:
                    when = history()
                    age = ''
                    if when:
                        caption = labels['last_calibration'].rstrip()
                        elapsed = localized_calibration_age(when, now(), labels)
                        separator = ' ' if caption.endswith((':', '：')) else ': '
                        age = caption + separator + elapsed
                except (OSError,ValueError,configparser.Error):
                    age = labels['no_calibration']
            view = (page, detail or age, target, enabled if page == 'landing' else True)
            if session is not None:
                view += (True,)
            if view != shown:
                overlay.texture(_render(*view, locale=locale, labels=labels))
                shown = view
            sleep(1/60 if visible else .1)
    finally:
        executor.shutdown(wait=True)
        sdk.stop()


def _presenter_environment():
    # SteamVR starts the registered absolute launcher without activating its
    # virtualenv. The SDK launches its companion presenter by executable name.
    bindir = Path(sys.executable).parent
    if os.access(bindir/'sranipal-linux-calibrate-vr', os.X_OK):
        path = os.environ.get('PATH', os.defpath)
        if str(bindir) not in path.split(os.pathsep):
            os.environ['PATH'] = str(bindir) + os.pathsep + path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--register', action='store_true', help='Install the SteamVR app manifest and start the dashboard')
    modes.add_argument('--unregister', action='store_true', help='Remove the dashboard registration')
    modes.add_argument('--eye-agreement', action='store_true', help='Show the headset eye-tracking opt-in prompt')
    parser.add_argument('--backend', choices=('auto', 'openvr', 'openxr'),
                        help='Use OpenXR on Monado or the SteamVR dashboard on OpenVR')
    parser.add_argument('--library', help='Path to the OpenVR library')
    parser.add_argument('--sdk-library', default=_default_sdk_library())
    args = parser.parse_args(argv)
    try:
        managing = args.register or args.unregister
        if managing and args.backend == 'openxr':
            raise ValueError('Dashboard registration requires SteamVR (--backend openvr)')
        backend = 'openvr' if managing else presentation_backend(args.backend, library=args.library)
        library = args.library or default_openvr_library()
        if args.eye_agreement:
            from .eye_agreement import launch_agreement
            return launch_agreement(EyeSettings.from_environment(), library, backend=backend,
                                    show_dashboard=lambda: _launch_dashboard(backend, library, args.sdk_library))

        if managing:
            path = _manifest_path()
            binary = shutil.which('sranipal-linux-dashboard')
            if not binary:
                sibling = Path(sys.executable).parent/'sranipal-linux-dashboard'
                binary = sibling if sibling.is_file() else None
            with OpenVR(library, 4) as vr:
                register(vr, binary=binary, path=path, remove=args.unregister, backend='openvr',
                         library=library, sdk_library=args.sdk_library)
            return 0

        _presenter_environment()
        # The native SDK launches the separate calibration presenter. Forward
        # this dashboard's runtime choice to that child as well.
        os.environ['SRANIPAL_LINUX_CALIBRATION_BACKEND'] = backend
        if backend == 'openvr':
            os.environ['SRANIPAL_LINUX_OPENVR_LIBRARY'] = library
        with ExitStack() as cleanup:
            session = None
            if backend == 'openxr':
                from .dashboard_session import StandaloneSession
                from .openxr_dashboard import OpenXRDashboardOverlay
                session = StandaloneSession(cleanup)
                if not session.owner:
                    return 0
                overlay = OpenXRDashboardOverlay(cleanup)
            else:
                vr = cleanup.enter_context(OpenVR(library, 2))
                overlay = DashboardOverlay(vr, cleanup)
            switch = EyeTrackingSwitch(EyeSettings.from_environment(), lambda: _launch_dashboard(
                backend, library, args.sdk_library, agreement=True))
            run(overlay, EyeSDK(args.sdk_library), switch=switch, session=session)
        return 0
    except KeyboardInterrupt:
        return 0
    except (OSError,RuntimeError,ValueError) as error:
        print(f'Calibration dashboard: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
