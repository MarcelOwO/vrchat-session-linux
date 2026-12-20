"""IPD selection matching the bundled calibration application's policy.

The explicit query function initializes OpenVR and can start or connect to an
external runtime; importing this module never loads or starts OpenVR.
"""
import math
import struct
import ctypes as C
from dataclasses import dataclass

DEFAULT_IPD_METERS=struct.unpack('<f',struct.pack('<f',.063))[0]
_SYSTEM_INTERFACE=b'FnTable:IVRSystem_026'
_GET_FLOAT_PROPERTY_INDEX=23

@dataclass(frozen=True)
class OpenVRIPDReading:
    value: float | None
    system_available: bool
    property_error: int | None
    init_error: int | None = None

    def selected_meters(self):
        return select_ipd_meters(self.value,system_available=self.system_available,property_error=self.property_error)

def query_openvr_ipd(library_path):
    """Explicitly query HMD 0's IPD using the Linux OpenVR C function table.

    The caller supplies the library path and controls invocation. No hardware
    or runtime access occurs during import or unless this function is called.
    An unavailable interface is reported separately from property errors.
    """
    if not isinstance(library_path,(str,bytes)) or not library_path:raise ValueError('Select an OpenVR library path')
    library=C.CDLL(library_path)
    init=library.VR_InitInternal;init.argtypes=[C.POINTER(C.c_int32),C.c_int32];init.restype=C.c_ssize_t
    generic=library.VR_GetGenericInterface;generic.argtypes=[C.c_char_p,C.POINTER(C.c_int32)];generic.restype=C.c_void_p
    shutdown=library.VR_ShutdownInternal;shutdown.argtypes=[];shutdown.restype=None
    error=C.c_int32(0);init(C.byref(error),3)  # VRApplication_Background
    if error.value:return OpenVRIPDReading(None,False,None,error.value)
    try:
        return read_openvr_ipd(library)
    finally:shutdown()

def read_openvr_ipd(library):
    """Read IPD through an already initialized and configured OpenVR library."""
    interface_error=C.c_int32(0);table=library.VR_GetGenericInterface(_SYSTEM_INTERFACE,C.byref(interface_error))
    if interface_error.value or not table:
        return OpenVRIPDReading(None,False,None,interface_error.value or None)
    slots=C.cast(table,C.POINTER(C.c_void_p));address=slots[_GET_FLOAT_PROPERTY_INDEX]
    if not address:raise RuntimeError('OpenVR IPD property function is absent')
    get_float=C.CFUNCTYPE(C.c_float,C.c_uint32,C.c_int32,C.POINTER(C.c_int32))(address)
    property_error=C.c_int32(0);value=get_float(0,2003,C.byref(property_error))
    return OpenVRIPDReading(float(value),True,property_error.value)

def select_ipd_meters(value,*,system_available,property_error):
    """Return the OpenVR property value, or the app's 0.063 m fallback.

    A successful value must be finite because the Linux device serializer
    cannot represent non-finite coordinates. No physical range is assumed.
    """
    if type(system_available) is not bool:raise ValueError('Expected OpenVR availability boolean')
    if not system_available:return DEFAULT_IPD_METERS
    if type(property_error) is not int:raise ValueError('Expected OpenVR property error code')
    if property_error!=0:return DEFAULT_IPD_METERS
    if isinstance(value,bool):raise ValueError('Expected IPD in meters')
    try:value=struct.unpack('<f',struct.pack('<f',value))[0]
    except (TypeError,OverflowError,struct.error) as error:raise ValueError('Invalid IPD in meters') from error
    if not math.isfinite(value):raise ValueError('IPD must be finite')
    return value
