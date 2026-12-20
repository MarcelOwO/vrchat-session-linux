"""Apply the calibration dashboard's unit-scale HMD pose to an OpenVR-local ray."""
from ctypes import c_float
from math import sqrt


def _f32(value):
    return c_float(value).value


def _quaternion_component(a, b, c, sign=1.0):
    # SRanipal_SteamVRUtils.GetRotation: preserve the order of float additions.
    diagonal = _f32(_f32(_f32(1.0 + a) + b) + c)
    magnitude = 0.5 * _f32(sqrt(max(0.0, diagonal)))
    # The shipped _copysign uses Mathf.Sign, for which either signed zero is positive.
    return magnitude if sign >= 0.0 else -magnitude


def dashboard_world_ray(rows, origin, direction):
    """Transform a headset-local OpenVR point and direction, without renormalizing.

    The original sets an unparented Unity object's position and quaternion, then
    invokes native TransformPoint/TransformDirection. This implements its
    unit-scale rigid transform using the managed Unity Quaternion-vector formula.
    """
    a, b, c = rows
    # Unity's reflected rotation S R S has the same diagonal as R. Its X/Y
    # antisymmetric differences change sign. Convert its quaternion back to
    # OpenVR axes after _copysign, including the exact half-turn case.
    x = -_quaternion_component(a[0], -b[1], -c[2], _f32(b[2] - c[1]))
    y = -_quaternion_component(-a[0], b[1], -c[2], _f32(c[0] - a[2]))
    z = _quaternion_component(-a[0], -b[1], c[2], _f32(b[0] - a[1]))
    w = _quaternion_component(a[0], b[1], c[2])

    xx, yy, zz = _f32(2*x*x), _f32(2*y*y), _f32(2*z*z)
    xy, xz, yz = _f32(2*x*y), _f32(2*x*z), _f32(2*y*z)
    wx, wy, wz = _f32(2*w*x), _f32(2*w*y), _f32(2*w*z)
    rotation = (
        (_f32(1-_f32(yy+zz)), _f32(xy-wz), _f32(xz+wy)),
        (_f32(xy+wz), _f32(1-_f32(xx+zz)), _f32(yz-wx)),
        (_f32(xz-wy), _f32(yz+wx), _f32(1-_f32(xx+yy))),
    )

    def rotate(row, v):
        xy_sum = _f32(_f32(row[0] * v[0]) + _f32(row[1] * v[1]))
        return _f32(xy_sum + _f32(row[2] * v[2]))

    world_origin = tuple(_f32(rotate(row, origin) + pose_row[3])
                         for row, pose_row in zip(rotation, rows))
    world_direction = tuple(rotate(row, direction) for row in rotation)
    return world_origin, world_direction
