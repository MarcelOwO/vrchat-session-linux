"""Packed lower-face image to SRanipal-v2 lip-frame processing pipeline.

Requires the exact private 1.3.1.1 graph/weights. This module does not acquire
camera images. Callers must validate the 800x400 packed camera layout and
provide actual capture sequence/timestamp metadata. Publishing is separate.
"""
import hashlib
from contextlib import contextmanager
import numpy as np
from .model_assets import asset_root
from .frames import LipWire,LipWireV1, validate_frame
from .legacy_tvm import LegacyModel, preprocess_image
from .lip_postprocess import LipPostprocessor
from .lip_numerics import create_lip_postprocessor, lip_numeric_backend
from .inference_backend import inference_backend, load_inference_model
from .rust_model import RustModel

GRAPH_SHA256 = "a6f67367ab081a0b2e0887802741ea5fe0b0d5a523c5ba938e38619667ecaa83"
PARAMS_SHA256 = "45d8f94445c8dc727e13fff30048453894e1b931c2affe74d1b75ff214755b28"

def _digest(path):
    digest=hashlib.sha256()
    with path.open("rb") as stream:
        while block:=stream.read(1024*1024):digest.update(block)
    return digest.hexdigest()

def _int32(value, name):
    if type(value) is not int or not -(2**31) <= value < 2**31:
        raise ValueError(f"{name} must be an explicit signed 32-bit integer")
    return value

def _raw_values(raw, count):
    """Validate and snapshot a model vector without borrowing mutable storage."""
    values = np.array(raw, dtype=np.float32, copy=True)
    if values.shape != (count,) or not np.isfinite(values).all() or np.any(values < 0):
        raise ValueError(f'Expected {count} finite nonnegative model outputs')
    return values

@contextmanager
def _processing_transaction(*processors):
    """Restore numerical histories if a frame cannot be produced."""
    snapshots=[(bytes(processor.memory),processor.output.copy()) for processor in processors]
    try:
        yield
    except BaseException:
        for processor,(memory,output) in zip(processors,snapshots):
            processor.memory[:]=memory
            processor.output[:]=output
        raise

def sdk_lip_frame(weights, frame_sequence, timestamp_ms):
    """Package all 60 caller-visible values without reordering or clipping."""
    weights=np.asarray(weights,dtype=np.float32)
    if weights.shape!=(60,) or not np.isfinite(weights).all():
        raise ValueError("Expected 60 finite postprocessed values")
    frame=LipWire()
    frame.frame=_int32(frame_sequence,"frame_sequence")
    frame.time=_int32(timestamp_ms,"timestamp_ms")
    frame.weights[:]=weights.tolist()
    validate_frame(frame)
    return frame

class LipTracker:
    """One sequential stream; use separate instances for separate cameras."""
    def __init__(self, assets=None):
        self.numeric_backend=lip_numeric_backend()
        self.inference_backend=inference_backend()
        root=asset_root(assets)/"model/LPrediction"
        graph,params=root/"lip_opencl.json",root/"lip_opencl.params"
        if _digest(graph)!=GRAPH_SHA256 or _digest(params)!=PARAMS_SHA256:
            raise ValueError("Lip pipeline requires the supplied SRanipal 1.3.1.1 model identity")
        self.model=load_inference_model('lip',graph,params,backend=self.inference_backend)
        self.postprocessor=create_lip_postprocessor(2,backend=self.numeric_backend)

    def predict_image(self, image):
        if type(self.model) is RustModel:
            raw=self.model.run_image(image)[0]
        else:
            tensor = preprocess_image(image, "lip", backend=getattr(self,'inference_backend',None))
            raw = self.model.run(tensor)[0]
        if raw.shape != (1,30):
            raise ValueError("Unexpected lip model output shape")
        return raw[0]

    def process_image(self,image,*,frame_sequence,timestamp_ms):
        # Validate metadata before inference or advancing state.
        _int32(frame_sequence,"frame_sequence");_int32(timestamp_ms,"timestamp_ms")
        return self.process_raw(self.predict_image(image),frame_sequence=frame_sequence,timestamp_ms=timestamp_ms)

    def process_raw(self,raw,*,frame_sequence,timestamp_ms):
        """Advance only this instance's history using one supplied model result."""
        _int32(frame_sequence,"frame_sequence");_int32(timestamp_ms,"timestamp_ms")
        raw = _raw_values(raw,30)
        with _processing_transaction(self.postprocessor):
            weights=self.postprocessor.step(raw)
            return sdk_lip_frame(weights,frame_sequence,timestamp_ms)

    def process_camera_image(self,image,*,swap_halves,frame_sequence,timestamp_ms):
        """Apply the selected recovered camera packing mode before inference."""
        from .lip_camera import pack_camera_frame
        return self.process_image(pack_camera_frame(image,swap_halves=swap_halves),
                                  frame_sequence=frame_sequence,timestamp_ms=timestamp_ms)

    def process_capture(self,frame,*,swap_halves,frame_sequence,timestamp_ms):
        """Process an acquired raw frame using caller-selected SDK metadata."""
        from .lip_capture import FacialFrame
        if not isinstance(frame,FacialFrame):raise TypeError('Expected a facial capture frame')
        packed=frame.packed_pixels(swap_halves=swap_halves)
        image=np.frombuffer(packed,dtype=np.uint8).reshape(400,800)
        return self.process_image(image,frame_sequence=frame_sequence,timestamp_ms=timestamp_ms)

class LipTrackerV1(LipTracker):
    """Legacy 27-value path, with independent postprocessing history."""
    def __init__(self,assets=None):
        super().__init__(assets);self.postprocessor=create_lip_postprocessor(1,backend=self.numeric_backend)

    def process_raw(self,raw,*,frame_sequence,timestamp_ms):
        _int32(frame_sequence,'frame_sequence');_int32(timestamp_ms,'timestamp_ms')
        raw = _raw_values(raw,30)
        with _processing_transaction(self.postprocessor):
            values=self.postprocessor.step(raw)
            frame=LipWireV1();frame.frame=frame_sequence;frame.time=timestamp_ms
            frame.weights[:]=values.tolist();validate_frame(frame)
            return frame

class LipTrackerDual(LipTracker):
    """One model inference and independent v1/v2 postprocessing histories."""
    def __init__(self,assets=None):
        super().__init__(assets);self.legacy_postprocessor=create_lip_postprocessor(1,backend=self.numeric_backend)

    def process_raw(self,raw,*,frame_sequence,timestamp_ms):
        _int32(frame_sequence,'frame_sequence');_int32(timestamp_ms,'timestamp_ms')
        raw = _raw_values(raw,30)
        with _processing_transaction(self.legacy_postprocessor,self.postprocessor):
            legacy_values=self.legacy_postprocessor.step(raw)
            legacy=LipWireV1();legacy.frame=frame_sequence;legacy.time=timestamp_ms
            legacy.weights[:]=legacy_values.tolist();validate_frame(legacy)
            modern=sdk_lip_frame(self.postprocessor.step(raw),frame_sequence,timestamp_ms)
            self.last_presence_score = float(raw[0])
            return legacy,modern
