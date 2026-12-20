"""Independent translation of the supplied HTC eye scalar filter.

EyePredictionModule.dll 1.3.1.1, initialization RVA10d00 and update RVA10da0.
This is an expression smoothing primitive, not a gaze estimator.
"""
import numpy as np

F = np.float32

def initialize_scalar(memory, offset, initial, covariance, process_noise, measurement_noise):
    """Preserve the original initialize-once flag and 32-byte state layout."""
    if memory[offset + 0x1c] == 1:
        return
    values = np.frombuffer(memory, dtype='<f4', count=7, offset=offset)
    values[:6] = (initial, 1, 1, process_noise, measurement_noise, covariance)
    # Gain at +18 and padding are deliberately retained by the original.
    memory[offset + 0x1c] = 1

def update_scalar(memory, offset, measurement):
    """Round each arithmetic operation as the original scalar SSE instructions."""
    v = np.frombuffer(memory, dtype='<f4', count=7, offset=offset)
    v[0] = F(v[1] * v[0])
    v[5] = F(F(F(v[1] * v[1]) * v[5]) + v[3])
    numerator = F(v[5] * v[2])
    denominator = F(F(F(v[5] * v[2]) * v[2]) + v[4])
    v[6] = F(numerator / denominator)
    residual = F(F(measurement) - F(v[2] * v[0]))
    v[0] = F(v[0] + F(v[6] * residual))
    v[5] = F(F(F(1) - F(v[6] * v[2])) * v[5])
    return v[0]
