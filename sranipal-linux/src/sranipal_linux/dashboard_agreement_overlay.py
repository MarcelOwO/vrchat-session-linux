"""SteamVR's controller-selectable first-use prompt and dimming overlay."""
import ctypes as C
import math
import time

from .calibration_dashboard import HEIGHT, KEY, WIDTH, _Event, _Mouse, _Pose, _check, _handle, _vec2
from .openvr_calibration_presenter import Matrix34


PROMPT_KEY = b'vive.pro.eye.eula.prompt'
BACKGROUND_KEY = b'vive.pro.eye.eula.background'
VISIBLE_IN_DASHBOARD = 1 << 15
SYSTEM_LASER_WHEN_VISIBLE = 1 << 16


def _matrix(position, yaw):
    c, s = math.cos(yaw), math.sin(yaw)
    matrix = Matrix34()
    matrix.m[0][:] = (c, 0, s, position[0])
    matrix.m[1][:] = (0, 1, 0, position[1])
    matrix.m[2][:] = (-s, 0, c, position[2])
    return matrix


class _PromptPlacement:
    """Retarget after a 30 degree turn, or leaving the .3–1 m viewing range."""
    def __init__(self):
        self.space = None
        self.target = self.start = self.current = None
        self.started = 0.

    def update(self, head, space, now):
        position = (head[0][3], head[1][3] - .2, head[2][3])
        # OpenVR HMDs look along -Z. Keep the panel level in tracking space.
        fx, fz = -head[0][2], -head[2][2]
        horizontal = math.hypot(fx, fz)
        if not all(math.isfinite(v) for v in (*position, fx, fz)):
            return None
        if horizontal < 1e-6:
            return None
        yaw = math.atan2(-fx, -fz)
        desired = (position[0] + .8 * fx / horizontal, position[1],
                   position[2] + .8 * fz / horizontal, yaw)
        if self.space != space or self.target is None:
            # Show the prompt in reach as soon as the first tracked pose arrives.
            self.space = space
            self.target = self.current = self.start = desired
            self.started = now
        else:
            tx, ty, tz, angle = self.target
            ahead = -(math.sin(angle) * fx + math.cos(angle) * fz)
            distance = math.dist((tx, ty, tz), position)
            if desired != self.target and (ahead < math.cos(math.pi / 6) or not .3 <= distance <= 1.):
                self.start, self.target, self.started = self.current, desired, now
            t = min(1., max(0., now - self.started))
            weight = 8 * t**4 if t < .5 else 1 - 8 * (1-t)**4
            xyz = tuple(a + weight * (b-a) for a,b in zip(self.start[:3], self.target[:3]))
            rotation = math.remainder(self.target[3] - self.start[3], 2*math.pi)
            self.current = (*xyz, self.start[3] + weight * rotation)
        return _matrix(self.current[:3], self.current[3])


class AgreementOverlay:
    """Two regular overlays. SteamVR's system laser supplies controller mouse events."""
    def __init__(self, vr, cleanup):
        def fn(slot, result, *params):
            return vr.function(b'IVROverlay_028', slot, result, *params)
        create = fn(1, C.c_int32, C.c_char_p, C.c_char_p, C.POINTER(_handle))
        destroy = fn(3, C.c_int32, _handle)
        width = fn(22, C.c_int32, _handle, C.c_float)
        flag = fn(11, C.c_int32, _handle, C.c_int32, C.c_bool)
        alpha = fn(16, C.c_int32, _handle, C.c_float)
        relative = fn(35, C.c_int32, _handle, C.c_uint32, C.POINTER(Matrix34))
        self.absolute = fn(33, C.c_int32, _handle, C.c_int32, C.POINTER(Matrix34))
        self.show = fn(43, C.c_int32, _handle)
        self.set_raw = fn(62, C.c_int32, _handle, C.c_void_p, C.c_uint32, C.c_uint32, C.c_uint32)
        self.event = fn(48, C.c_bool, _handle, C.POINTER(_Event), C.c_uint32)
        self.dashboard = fn(72, None, C.c_char_p)
        self.quit = vr.function(b'IVRSystem_026', 47, None)
        self.system_event = vr.function(b'IVRSystem_026', 30, C.c_bool, C.POINTER(_Event), C.c_uint32)
        self.tracking_space = vr.function(b'IVRCompositor_029', 1, C.c_int32)
        self.pose = vr.function(b'IVRCompositor_029', 4, C.c_int32, C.c_uint32, C.POINTER(_Pose), C.POINTER(_Pose))

        self.handle, self.background = _handle(), _handle()
        for handle, key, name, meters in (
            (self.handle, PROMPT_KEY, b'VIVE Eye Tracking', .8),
            (self.background, BACKGROUND_KEY, b'VIVE Eye Tracking Background', 30.),
        ):
            _check('CreateOverlay', create(key, name, C.byref(handle)))
            cleanup.callback(destroy, handle)
            _check('SetOverlayWidthInMeters', width(handle, meters))
            _check('SetOverlayFlag(VisibleInDashboard)', flag(handle, VISIBLE_IN_DASHBOARD, True))
        _check('SetOverlayAlpha', alpha(self.background, .75))
        _check('SetOverlayTransformTrackedDeviceRelative', relative(
            self.background, 0, C.byref(_matrix((0., 0., -3.5), 0.))))
        pixel = (C.c_uint8 * 4)(0, 0, 0, 255)
        _check('SetOverlayRaw(background)', self.set_raw(self.background, pixel, 1, 1, 4))
        _check('SetOverlayMouseScale', fn(52, C.c_int32, _handle, C.POINTER(_vec2))(
            self.handle, C.byref(_vec2(WIDTH, HEIGHT))))
        _check('SetOverlayInputMethod', fn(50, C.c_int32, _handle, C.c_int32)(self.handle, 1))
        _check('SetOverlayFlag(system laser)', flag(self.handle, SYSTEM_LASER_WHEN_VISIBLE, True))
        self.placement = _PromptPlacement()
        self.has_texture = self.visible = False

    def texture(self, rgba):
        h, w, channels = rgba.shape
        if (w, h, channels) != (WIDTH, HEIGHT, 4) or rgba.dtype.name != 'uint8' or not rgba.flags.c_contiguous:
            raise ValueError('Agreement overlay requires a contiguous dashboard-sized RGBA8 image')
        _check('SetOverlayRaw(prompt)', self.set_raw(self.handle, rgba.ctypes.data, w, h, channels))
        self.has_texture = True

    def _update_pose(self):
        if not self.has_texture:
            return
        pose = _Pose()
        if self.pose(0, C.byref(pose), None) or not pose.valid or not pose.connected:
            return
        space = self.tracking_space()
        matrix = self.placement.update(pose.matrix.m, space, time.monotonic())
        if matrix is None:
            return
        _check('SetOverlayTransformAbsolute', self.absolute(self.handle, space, C.byref(matrix)))
        if not self.visible:
            _check('ShowOverlay(prompt)', self.show(self.handle))
            _check('ShowOverlay(background)', self.show(self.background))
            self.visible = True

    def events(self):
        event = _Event()
        while self.system_event(C.byref(event), C.sizeof(event)):
            if event.kind == 700:
                yield 'quit', None
                return
        self._update_pose()
        while self.event(self.handle, C.byref(event), C.sizeof(event)):
            if event.kind == 700:
                yield 'quit', None
                return
            if event.kind in (301, 302):
                mouse = _Mouse.from_buffer_copy(event.data)
                if mouse.button == 1:
                    event_type = 'down' if event.kind == 301 else 'up'
                    yield event_type, (mouse.x, HEIGHT - mouse.y), mouse.cursor

    def show_dashboard(self):
        self.dashboard(KEY)
