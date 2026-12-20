"""Headset-local ray used by the shipped SRanipal v2 calibration dashboard."""
import ctypes as C
import math


DASHBOARD_RAY_MODEL = 'sranipal-v2-dashboard'
# Both bases are their own inverses. The wrapper changes direction X only.
SDK_ORIGIN_FROM_OPENVR = ((1.,0.,0.,0.), (0.,1.,0.,0.), (0.,0.,-1.,0.))
SDK_DIRECTION_FROM_OPENVR = ((-1.,0.,0.), (0.,1.,0.), (0.,0.,-1.))


def unity_unit_direction(vector):
    """Unity Ray normalizes a Vector3 using float arithmetic and kEpsilon."""
    x, y, z = vector
    f32 = C.c_float
    squared_xy = f32(f32(x*x).value + f32(y*y).value).value
    length = f32(math.sqrt(f32(squared_xy + f32(z*z).value).value)).value
    if not math.isfinite(length) or length <= f32(1.e-5).value:
        return None
    return tuple(f32(value / length).value for value in vector)


def dashboard_local_ray(eye):
    if not eye.validity & 2:
        return None
    o, d = eye.origin_mm, eye.direction
    scale = C.c_float(.001).value
    origin = tuple(C.c_float(value * scale).value for value in (o.x, o.y, -o.z))
    direction = unity_unit_direction((-d.x, d.y, -d.z))
    if direction is None or not all(map(math.isfinite, origin)):
        return None
    return origin, direction
