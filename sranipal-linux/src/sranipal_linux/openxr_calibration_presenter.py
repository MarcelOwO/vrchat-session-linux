"""Monado/OpenXR overlay backend for the common calibration visuals.

The native helper requires XR_EXTX_overlay and owns a separate overlay session.
It never substitutes a foreground scene session. Runtime access begins only on
explicit construction; importing this module has no device effects.
"""
import ctypes as C
import math
import struct
import time

from .calibration_visuals import CalibrationVisuals, Matrix34
from .openvr_ipd import OpenVRIPDReading
from .openxr_overlay_transport import OpenXROverlayTransport, OpenXROverlayError


class OpenXRIPDReading(OpenVRIPDReading):
    source = 'OpenXR stereo views'


class OpenXRCalibrationPresenter(CalibrationVisuals):
    def __init__(self, *, coordinate_map, width_meters=.025, frame='headset',
                 animate=False, clock=time.monotonic, sleep=time.sleep,
                 command=None, transport=None, timeout=10.):
        if frame != 'headset':
            raise ValueError('The OpenXR calibration overlay requires headset-relative targets')
        self._configure(coordinate_map=coordinate_map, width_meters=width_meters,
                        frame=frame, animate=animate, clock=clock, sleep=sleep)
        self.transport = transport if transport is not None else OpenXROverlayTransport(command, timeout=timeout)
        self._renderer_failed = False
        self.initialized = True
        try:
            handle = C.c_uint64()
            self._check('create', b'sranipal-linux.calibration', b'Calibration', C.byref(handle))
            self.handle = handle.value
            self._check('width', self.handle, width_meters)
            self._check('raw', self.handle, C.cast(self._texture, C.c_void_p), 64, 64, 4)
        except BaseException as error:
            try:
                self.close()
            except (OpenXROverlayError, OSError) as cleanup_error:
                if hasattr(error, 'add_note'):
                    error.add_note(f'Presentation cleanup also failed: {cleanup_error}')
            raise

    def _request(self, opcode, handle=0, payload=b''):
        try:
            return self.transport.request(opcode, handle, payload)
        except OpenXROverlayError as error:
            # Missing valid poses is the one supported recoverable reply. Other
            # failures are retained so later EOF during cleanup cannot replace
            # the operation's known result after the workflow handles it.
            if opcode != 8 or error.status != 2:
                self._renderer_failed = True
            raise

    def _invalid_reply(self, message):
        self._renderer_failed = True
        return OpenXROverlayError(message)

    def _check(self, name, *args):
        payload = b''
        if name == 'create':
            response = self._request(1)
            if len(response) != 4:
                raise self._invalid_reply('Invalid OpenXR overlay handle reply')
            handle, = struct.unpack('<I', response)
            if not handle:
                raise self._invalid_reply('OpenXR returned a null overlay handle')
            C.cast(args[2], C.POINTER(C.c_uint64))[0] = handle
            return
        handle = args[0]
        if name == 'width':
            width = float(args[1])
            if not math.isfinite(width) or width <= 0:
                raise OpenXROverlayError('Overlay width must be positive and finite')
            opcode, payload = 3, struct.pack('<f', width)
        elif name == 'transform':
            if args[1] != 0:
                raise OpenXROverlayError('OpenXR calibration targets must be relative to the headset')
            matrix = C.cast(args[2], C.POINTER(Matrix34)).contents.m
            if any(matrix[row][col] != float(row == col) for row in range(3) for col in range(3)):
                raise OpenXROverlayError('Unsupported calibration overlay rotation')
            opcode, payload = 4, struct.pack('<3f', *(matrix[row][3] for row in range(3)))
        elif name == 'raw':
            pointer, width, height, channels = args[1:]
            if (type(width) is not int or type(height) is not int or channels != 4
                    or width <= 0 or height <= 0 or width*height*4+8 > 4*1024*1024):
                raise OpenXROverlayError('Expected a bounded RGBA8 overlay image')
            opcode = 7
            payload = struct.pack('<II', width, height) + C.string_at(pointer, width*height*4)
        elif name in ('destroy', 'show', 'hide'):
            opcode = {'destroy': 2, 'show': 5, 'hide': 6}[name]
        else:
            raise OpenXROverlayError(f'Unsupported OpenXR overlay operation: {name}')
        if self._request(opcode, handle, payload):
            raise self._invalid_reply('Unexpected payload in OpenXR overlay acknowledgment')

    def confirm_visible_target(self):
        """Submit the held target on a fresh renderable frame before Collect."""
        if self.handle is None or self.last_position is None:
            raise OpenXROverlayError('No calibration target is visible')
        self._check('show', self.handle)

    def read_ipd(self):
        if self.handle is None:
            raise OpenXROverlayError('Overlay is closed')
        try:
            response = self._request(8)
        except OpenXROverlayError as error:
            if getattr(error, 'status', None) != 2:
                raise
            return OpenXRIPDReading(None, False, None)
        if len(response) != 4:
            raise self._invalid_reply('Invalid OpenXR IPD reply')
        value, = struct.unpack('<f', response)
        if not math.isfinite(value) or value <= 0:
            raise self._invalid_reply('OpenXR returned an invalid stereo IPD')
        return OpenXRIPDReading(value, True, 0)

    def dashboard_visible(self):
        if self.handle is None:
            raise OpenXROverlayError('Overlay is closed')
        try:
            self.transport.check_alive()
        except OpenXROverlayError:
            self._renderer_failed = True
            raise
        # OpenXR has no portable dashboard-visibility query. Session loss is a
        # helper error; it must not be mistaken for a dashboard cancellation.
        return False

    def _shutdown(self):
        self.transport.close()

    def close(self):
        process = getattr(self.transport, 'process', None)
        failed_before_cleanup = (self._renderer_failed
                                 or getattr(self.transport, '_closed', False)
                                 or getattr(self.transport, 'closed', False)
                                 or (process is not None and process.poll() is not None))
        try:
            super().close()
        except OpenXROverlayError:
            # After a renderer failure there may be no peer left to acknowledge
            # Destroy. The transport still reaps its owned child in its finally
            # block. Do not replace a known calibration result with that EOF.
            # Check the state *before* cleanup: successful process reaping must
            # not silently turn a new Destroy/Close failure into success.
            if not failed_before_cleanup or (process is not None and process.poll() is None):
                raise
