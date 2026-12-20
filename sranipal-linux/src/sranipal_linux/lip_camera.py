"""Recovered face-camera frame packing; this module does not open a camera.

LCameraModule.dll VA3390 applies either direct output or, when its internal
mode byte is set, horizontally concatenates the right 400x400 ROI before the
left 400x400 ROI. The device/mode selection and camera pixel format are not
verified on hardware; the caller must explicitly select the observed mode.
"""
import numpy as np

def source_lip_metadata(previous_frame,clock_ticks):
    """Original camera counter advance and signed SDK clock copy.

    Caller supplies the clock() result; its Windows epoch is not inferred.
    """
    if type(previous_frame) is not int or not 0<=previous_frame<=0xffffffff:
        raise ValueError('Expected uint32 previous camera frame')
    if type(clock_ticks) is not int or not -(1<<31)<=clock_ticks<(1<<31):
        raise ValueError('Expected signed 32-bit camera clock')
    current=(previous_frame+1)&0xffffffff
    return (current if current<1<<31 else current-(1<<32)),clock_ticks

def build_camera_mode_request(report_length):
    """Build the original mode-read request body without sending it.

    The caller supplies the negotiated transport report length. This reproduces
    the one-byte read request assembled by the original module; device and
    transport details are not yet verified.
    """
    if type(report_length) is not int or not 17<=report_length<=65536:
        raise ValueError('Expected a report length between 17 and 65536')
    report=bytearray(report_length)
    report[:13]=bytes.fromhex('51 a2 60 04 01 80 18 11 14 90 01 00 01')
    return bytes(report)

def packing_mode_from_query_response(response):
    """Extract the mode from a successful 0x56 response, without I/O.

    The returned byte is at offset 17 in the raw response, after the response
    marker and the original helper's 16-byte envelope. This strict helper
    rejects a missing marker instead of treating a failed query as a result.
    Actual transport framing and device support remain unverified.
    """
    if not isinstance(response,bytes) or len(response)<18 or response[0]!=0x56:
        raise ValueError('Expected a complete facial camera 0x56 response')
    return response[17]!=0

def packing_mode_from_command_buffer(buffer):
    """Interpret the original 64-byte camera-mode command buffer.

    This decodes the buffer after the Windows helper returns. It does not
    establish that a device actually replied or that the bytes came from the
    selected camera. The source defaults to native order on other command
    types, including failed or unavailable queries.
    """
    if not isinstance(buffer,bytes) or len(buffer)!=64:
        raise ValueError('Expected the 64-byte facial camera command buffer')
    return buffer[3]==1 and buffer[8]!=0

def pack_camera_frame(image,*,swap_halves):
    if type(swap_halves) is not bool:raise ValueError('Explicit packing mode is required')
    if not isinstance(image,np.ndarray) or image.dtype!=np.uint8 or image.shape!=(400,800):
        raise ValueError('Expected a grayscale uint8 400x800 camera image')
    if swap_halves:return np.concatenate((image[:,400:800],image[:,0:400]),axis=1)
    return np.array(image,copy=True,order='C')
