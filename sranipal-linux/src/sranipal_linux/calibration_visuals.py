"""Shared calibration images, fitting cues and target animations.

Backends provide `_check`, `_shutdown`, `read_ipd` and `dashboard_visible`.
The bounded operations use explicit pixel buffers and 3x4 transforms; this
module never loads a VR library or connects to a runtime.
"""
import ctypes as C
import math
import os
from pathlib import Path

class CalibrationPresentationError(RuntimeError):
    pass

class Matrix34(C.Structure):
    _fields_=[('m',(C.c_float*4)*3)]

def _mapping(value):
    try:rows=tuple(tuple(row) for row in value)
    except TypeError as error:raise ValueError('Expected an explicit 3x4 coordinate map') from error
    if len(rows)!=3 or any(len(row)!=4 for row in rows):raise ValueError('Expected an explicit 3x4 coordinate map')
    if any(isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(x) for row in rows for x in row):
        raise ValueError('Coordinate map must contain finite numbers')
    return rows

def _texture():
    pixels=bytearray(64*64*4)
    for y in range(64):
        for x in range(64):
            radius=(x-31.5)**2+(y-31.5)**2
            if radius<=30**2:
                color=0 if radius<=7**2 else 255
                pixels[(y*64+x)*4:(y*64+x+1)*4]=bytes((color,color,color,255))
    return (C.c_ubyte*len(pixels)).from_buffer_copy(pixels)

class CalibrationVisuals:
    def _configure(self, *, coordinate_map, width_meters, frame, animate, clock, sleep):
        self.coordinate_map=_mapping(coordinate_map)
        if frame not in ('headset','seated','standing'):raise ValueError('Select headset, seated or standing frame')
        self.frame=frame
        self.animate=animate
        self.clock=clock
        self.sleep=sleep
        self.last_position=None
        self._hint_handle = None
        self._hint_until = None
        self._fit_labels = None
        self._fit_cue = None
        self._dashboard_was_open = None
        self.width=width_meters
        if isinstance(width_meters,bool) or not isinstance(width_meters,(int,float)) or not math.isfinite(width_meters) or not 0<width_meters<=1:
            raise ValueError('Overlay width must be finite and in (0,1] metres')
        self.handle = None
        self.initialized = False
        self._texture = _texture()

    def _label_atlas(self):
        import numpy as np
        if self._fit_labels is None:
            with np.load(Path(__file__).parent / 'assets/calibration-fit-labels.npz', allow_pickle=False) as atlas:
                self._fit_labels = dict(atlas)
        return self._fit_labels

    def begin_running_hint(self):
        """Show the reference running hint while the processor starts calibration."""
        import numpy as np
        if self.handle is None:
            raise CalibrationPresentationError('Overlay is closed')
        if self._hint_handle is not None:
            raise CalibrationPresentationError('Calibration hint is already visible')
        mask = self._label_atlas()['running-hint']
        board = np.empty((*mask.shape, 4), dtype=np.uint8)
        board[:, :, :3] = 255
        board[:, :, 3] = mask
        handle = C.c_uint64(0)
        self._check('create', f'sranipal-linux.calibration.hint.{os.getpid()}'.encode(),
                    b'SRanipal calibration instruction', C.byref(handle))
        self._hint_handle = handle.value
        try:
            height, width = mask.shape
            self._check('raw', handle.value, C.c_void_p(board.ctypes.data), width, height, 4)
            # Hint Y is 57.3 canvas pixels above the instruction panel origin.
            self._place((0., -.14978, -2.), handle=handle.value)
            self._check('width', handle.value, .88)
            self._check('show', handle.value)
            self._hint_until = self.clock() + 2.
        except BaseException as error:
            try:
                self._end_running_hint()
            except (CalibrationPresentationError, OSError) as cleanup_error:
                if hasattr(error, 'add_note'):
                    error.add_note(f'Hint cleanup also failed: {cleanup_error}')
            raise

    def _end_running_hint(self):
        handle = self._hint_handle
        self._hint_until = None
        self._hint_handle = None
        if handle is not None:
            self._check('destroy', handle)

    def _update_running_hint(self):
        if self._hint_until is not None and self.clock() >= self._hint_until:
            self._end_running_hint()

    def show_result(self, success):
        """Show the completed Windows-profile calibration outcome for three seconds."""
        if self.handle is None:
            raise CalibrationPresentationError('Overlay is closed')
        if type(success) is not bool:
            raise TypeError('Expected a completed calibration outcome')
        if self._hint_until is not None:
            # A fast failure can finish the processor before the parallel
            # RunningCoroutine has finished displaying its startup hint.
            self.wait(max(0., self._hint_until - self.clock()))
            self._end_running_hint()
        board = self._label_atlas()['result-success' if success else 'result-failure']
        height, width, channels = board.shape
        self.clear()
        self._check('raw', self.handle, C.c_void_p(board.ctypes.data), width, height, channels)
        # Instruction at (0,-.23,2), board at (2.142857,141) on its world-space canvas.
        self._place((.003, -.0326, -2.))
        self._check('width', self.handle, width*.0014)
        self._check('show', self.handle)
        try:
            self.wait(3.)
        finally:
            self.clear()

    def watch_dashboard(self):
        self._dashboard_was_open = self.dashboard_visible()

    def check_dashboard(self):
        self._update_running_hint()
        if self._dashboard_was_open is None:
            return
        visible = self.dashboard_visible()
        activated = visible and not self._dashboard_was_open
        self._dashboard_was_open = visible
        if activated:
            from .calibration_fit import FittingCancelled
            raise FittingCancelled('Calibration cancelled from the SteamVR dashboard')

    def wait(self, seconds):
        if self._dashboard_was_open is None and self._hint_until is None:
            self.sleep(seconds)
            return
        until = self.clock() + seconds
        while True:
            self.check_dashboard()
            remaining = until - self.clock()
            if remaining <= 0:
                return
            self.sleep(min(.05, remaining))

    def show_fit_cue(self, cue, progress, *, marker=None, height_arrow=None):
        import numpy as np
        filled = round(progress * 100)
        track = None
        if marker is not None:
            stage, position = marker
            fraction = 1 - position if stage == 'height' else (position+1)/2
            track = stage, round(100 * max(0., min(1., fraction)))
        if self._fit_cue == (cue, filled, track, height_arrow):
            return
        mask = self._label_atlas()[cue]
        height, width = mask.shape
        rgba = np.empty((height, width, 4), dtype=np.uint8)
        rgba[:, :, :3] = np.maximum(mask[:, :, None], 18)
        rgba[:, :, 3] = 255
        completed = cue in ('height-ok', 'ipd-ok')
        marker_color = (86, 217, 246) if completed or cue == 'aligned' else (255, 255, 255)
        if track is not None:
            stage, percent = track
            if stage == 'height':
                row = 14 + round(percent * .60)
                rgba[14:75, 12:15, :3] = 124
                rgba[35:54, 12:15, :3] = (92, 211, 183)
                rgba[row-2:row+3, 7:20, :3] = marker_color
            else:
                column = width//2 - 100 + 2*percent
                rgba[75:78, width//2-100:width//2+101, :3] = 124
                rgba[71:82, width//2-1:width//2+2, :3] = (92, 211, 183)
                rgba[72:81, column-2:column+3, :3] = marker_color
        if height_arrow is not None:
            # The height guide keeps its last arrow through a tracking dropout.
            rows = np.arange(6)
            tip = 33 + rows if height_arrow == 'up' else 49 - rows
            rgba[34:49, 28:31, :3] = 255
            rgba[tip, 29-rows, :3] = rgba[tip, 29+rows, :3] = 255
        if completed:
            # The completion check replaces the progress bar during the hold.
            for step in range(14):
                row = 46 + step if step < 5 else 56 - step
                col = width - 32 + step
                rgba[row:row+3, col:col+3, :3] = marker_color
        if filled:
            rgba[-7:, :round(width*filled/100), :3] = (92, 211, 183)
        self._check('raw', self.handle, C.c_void_p(rgba.ctypes.data), width, height, 4)
        if self._fit_cue is None:
            self._place((0., 0., -1.))
            self._check('width', self.handle, .74)
            self._check('show', self.handle)
        self._fit_cue = cue, filled, track, height_arrow

    def end_fit(self):
        self.clear()
        self._check('raw', self.handle, C.cast(self._texture, C.c_void_p), 64, 64, 4)
        self._check('width', self.handle, self.width)
        self._fit_cue = None

    def target_position(self,point):
        """Validate and transform an SDK target without changing the overlay."""
        try:point=tuple(point)
        except TypeError as error:raise ValueError('Expected three target coordinates') from error
        if len(point)!=3 or any(isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) for v in point):
            raise ValueError('Expected three finite target coordinates')
        position=[sum(row[i]*point[i] for i in range(3))+row[3] for row in self.coordinate_map]
        if not all(math.isfinite(v) and abs(v)<=100 for v in position):
            raise ValueError('Mapped target must be finite and bounded')
        position=tuple(C.c_float(v).value for v in position)
        if self.frame=='headset' and position[2]>=0:
            raise ValueError('Headset-relative target must be in front of the HMD')
        return position

    def present(self,point,index,total):
        if self.handle is None:raise CalibrationPresentationError('Overlay is closed')
        position = self.target_position(point)
        self._check('hide',self.handle)
        previous = self.last_position
        if self.animate and index and previous is not None:
            self.wait(.5)
            def transition(t):
                fraction = t * (2 - t)
                self._place([a + (b-a)*fraction for a,b in zip(previous,position)])
                self._check('width', self.handle, self.width*fraction)
            self._animate(.5, transition, reveal=True)
        elif self.animate:
            self._place(position)
            self.wait(2.)
            def appear(t):
                u = 1 - t
                fraction = 1 - u**3 + u*math.sin(math.pi*u)
                self._check('width', self.handle, self.width*fraction)
            self._animate(1., appear, reveal=True)
        else:
            self._place(position)
            self._check('show',self.handle)
        if self.animate:
            self._place(position)
            self._check('width', self.handle, self.width)
            self.wait(.5)
        self.last_position = position

    def _place(self, position, *, handle=None):
        if handle is None:
            handle = self.handle
        matrix=Matrix34()
        for i in range(3):matrix.m[i][i]=1;matrix.m[i][3]=position[i]
        if self.frame=='headset':self._check('transform',handle,0,C.byref(matrix))
        else:self._check('absolute',handle,0 if self.frame=='seated' else 1,C.byref(matrix))

    def _animate(self, duration, update, *, reveal=False):
        start = self.clock()
        end = start + duration
        now = start
        while now < end:
            self.sleep(min(1/90, end-now))
            self.check_dashboard()
            now = self.clock()
            progress = 1. if now >= end else (now-start)/duration
            if progress > 0:
                update(progress)
                if reveal:
                    self._check('show', self.handle)
                    reveal = False

    def point_collected(self):
        if self.animate:
            self.wait(.2)
            def shrink(t):
                if t < 1:
                    self._check('width', self.handle, self.width*(1-t)**2)
            self._animate(.2, shrink)
            self._check('hide', self.handle)

    def clear(self):
        if self.handle is not None:self._check('hide',self.handle)
        self.last_position=None

    def close(self):
        handle=self.handle;self.handle=None
        try:
            try:
                self._end_running_hint()
            finally:
                if handle is not None:self._check('destroy',handle)
        finally:
            if self.initialized:self.initialized=False;self._shutdown()
    def __enter__(self):return self
    def __exit__(self, kind, error, traceback):
        if kind is None:
            self.close()
        else:
            try:
                self.close()
            except (CalibrationPresentationError, OSError) as cleanup_error:
                # A lost renderer can reject destroy after the command that
                # originally failed. Keep that first failure as the diagnosis.
                if hasattr(error, 'add_note'):
                    error.add_note(f'Presentation cleanup also failed: {cleanup_error}')
