"""Explicit OpenVR backend for shared calibration presentation.

Construction may connect to or launch the selected OpenVR runtime. Importing
this module does not initialize VR.
"""
import ctypes as C
import os
import time
from .calibration_visuals import (CalibrationVisuals, CalibrationPresentationError,
                                  Matrix34, _mapping, _texture)

# Preserve the existing public exception name for both presentation backends.
OpenVROverlayError = CalibrationPresentationError
_INTERFACE=b'FnTable:IVROverlay_028'
_SLOTS={'create':1,'destroy':3,'width':22,'absolute':33,'transform':35,'show':43,'hide':44,'raw':62}
_OVERLAY_VISIBLE_SLOT = 45
_DASHBOARD_VISIBLE_SLOT = 68

class OpenVRCalibrationPresenter(CalibrationVisuals):
    """Overlay implementing the CalibrationSequence presenter.

    ``coordinate_map`` maps HTC points in metres to the selected OpenVR
    headset, seated or standing coordinate frame. It must be independently
    calibrated/verified before live use.
    The OpenVR connection is owned by this object; do not share its process
    with other code that independently initializes or shuts down OpenVR.
    """
    def __init__(self,library_path,*,coordinate_map,width_meters=.025,frame='headset',library=None,
                 animate=False, clock=time.monotonic, sleep=time.sleep):
        self._configure(coordinate_map=coordinate_map, width_meters=width_meters,
                        frame=frame, animate=animate, clock=clock, sleep=sleep)
        if not isinstance(library_path,(str,bytes)) or not library_path:raise ValueError('Select an OpenVR library path')
        self.lib=library if library is not None else C.CDLL(library_path)
        self.lib.VR_InitInternal.argtypes=[C.POINTER(C.c_int32),C.c_int32];self.lib.VR_InitInternal.restype=C.c_ssize_t
        self.lib.VR_GetGenericInterface.argtypes=[C.c_char_p,C.POINTER(C.c_int32)];self.lib.VR_GetGenericInterface.restype=C.c_void_p
        self.lib.VR_ShutdownInternal.argtypes=[];self.lib.VR_ShutdownInternal.restype=None
        error=C.c_int32(0);self.lib.VR_InitInternal(C.byref(error),2)
        if error.value:raise OpenVROverlayError(f'OpenVR initialization failed: {error.value}')
        self.initialized=True
        try:
            table=self.lib.VR_GetGenericInterface(_INTERFACE,C.byref(error))
            if error.value or not table:raise OpenVROverlayError(f'OpenVR overlay interface unavailable: {error.value}')
            slots=C.cast(table,C.POINTER(C.c_void_p));self._functions={}
            query_visible = slots[_OVERLAY_VISIBLE_SLOT]
            self._overlay_visible = C.CFUNCTYPE(C.c_bool, C.c_uint64)(query_visible) if query_visible else None
            query_dashboard = slots[_DASHBOARD_VISIBLE_SLOT]
            self._dashboard_visible = C.CFUNCTYPE(C.c_bool)(query_dashboard) if query_dashboard else None
            signatures={'create':(C.c_char_p,C.c_char_p,C.POINTER(C.c_uint64)),
                        'destroy':(C.c_uint64,),'width':(C.c_uint64,C.c_float),
                        'absolute':(C.c_uint64,C.c_int32,C.POINTER(Matrix34)),
                        'transform':(C.c_uint64,C.c_uint32,C.POINTER(Matrix34)),
                        'show':(C.c_uint64,),'hide':(C.c_uint64,),
                        'raw':(C.c_uint64,C.c_void_p,C.c_uint32,C.c_uint32,C.c_uint32)}
            for name,index in _SLOTS.items():
                if not slots[index]:raise OpenVROverlayError(f'OpenVR overlay function missing: {name}')
                self._functions[name]=C.CFUNCTYPE(C.c_int32,*signatures[name])(slots[index])
            handle=C.c_uint64(0)
            self._check('create',f'sranipal-linux.calibration.{os.getpid()}'.encode(),b'SRanipal Linux calibration',C.byref(handle))
            self.handle=handle.value
            self._check('width',self.handle,width_meters)
            self._check('raw',self.handle,C.cast(self._texture,C.c_void_p),64,64,4)
        except BaseException:
            self.close();raise

    def _check(self,name,*args):
        code=self._functions[name](*args)
        if code:raise OpenVROverlayError(f'OpenVR overlay {name} failed: {code}')

    def read_ipd(self):
        from .openvr_ipd import read_openvr_ipd
        if self.handle is None:
            raise OpenVROverlayError('Overlay is closed')
        return read_openvr_ipd(self.lib)

    def confirm_visible_target(self):
        if self.handle is None or self.last_position is None:
            raise OpenVROverlayError('No calibration target is active')
        if self._overlay_visible is None:
            raise OpenVROverlayError('OpenVR target visibility query unavailable')
        if not self._overlay_visible(self.handle):
            raise OpenVROverlayError('OpenVR reports the calibration target is hidden')

    def dashboard_visible(self):
        if self.handle is None or self._dashboard_visible is None:
            raise OpenVROverlayError('OpenVR dashboard visibility query unavailable')
        return self._dashboard_visible()

    def _shutdown(self):
        self.lib.VR_ShutdownInternal()
