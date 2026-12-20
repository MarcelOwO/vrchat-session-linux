"""Packed eye-image inference and independent expression postprocessing.

This does not acquire images or estimate gaze/pupils. Results are internal
30-slot numerical outputs, not final SDK frames. Origin validity must come
from a real tracking source and must never be inferred from this CNN.
"""
from dataclasses import dataclass
import json
import numpy as np
from .model_assets import asset_root
from . import legacy_tvm
from .legacy_tvm import LegacyModel, preprocess_image
from .eye_numerics import create_eye_postprocessor, eye_numeric_backend
from .lip_tracker import _digest, _int32, _raw_values
from .inference_backend import inference_backend, load_inference_model
from .rust_model import RustModel

GRAPH_SHA256='c27943619e891faaa4047fa06e5f9ba65de36e83c751a52730a0344a53fa1859'
PARAMS_SHA256='bac8013e0423068924f190a1de44afd5e1dd0c7c10d1d394926e46fc1b075ded'

_MODEL_TYPE = LegacyModel
_MODEL_RUN = LegacyModel.run
_NATIVE_IMAGE = RustModel.run_image
_PREPROCESS = preprocess_image
_CONV = legacy_tvm.conv_valid
_POOL = legacy_tvm.pool2

def _model_structure(model):
    # The graph and its derived runtime lists are public and may be edited
    # independently. Keep the cache restricted to the validated loaded graph.
    return json.dumps((model.graph,model.nodes,model.shapes,model.row_ptr,model.input_shape),
                      sort_keys=True,separators=(',',':'))

@dataclass(frozen=True)
class EyeExpressionResult:
    frame_sequence: int
    timestamp_ms: int
    left_origin_valid: bool
    right_origin_valid: bool
    raw: tuple[float, ...]
    processed: tuple[float, ...]

class EyeTracker:
    """Sequential expression pipeline for one explicitly identified stream."""
    def __init__(self, assets=None):
        self.numeric_backend=eye_numeric_backend()
        self.inference_backend=inference_backend()
        root=asset_root(assets)/'model/EyePrediction'
        graph,params=root/'00-0000.params_opencl.json',root/'00-0000.params_opencl.params'
        if _digest(graph)!=GRAPH_SHA256 or _digest(params)!=PARAMS_SHA256:
            raise ValueError('Eye pipeline requires the supplied SRanipal 1.3.1.1 model identity')
        self.model=load_inference_model('eye',graph,params,backend=self.inference_backend)
        self.postprocessor=create_eye_postprocessor(backend=self.numeric_backend)
        self._cache_native_model = self.model if type(self.model) is RustModel else None
        self._cache_native_token = self.model.cache_token if self._cache_native_model else None
        self._cache_model = self.model if type(self.model) is _MODEL_TYPE else None
        self._cache_parameters = (() if self._cache_model is None else
            tuple((name,value,value.shape,value.dtype,value.strides)
                  for name,value in self.model.params.items()))
        self._cache_structure = None if self._cache_model is None else _model_structure(self.model)
        self._cache_operators = getattr(self.model,'_operators',None)
        self._cache_inference_backend = self.inference_backend
        self._cached_image = None
        self._cached_raw = None
        self._actual_model_runs = 0
        self._inference_cache_hits = 0

    @property
    def inference_cache_info(self):
        """Bounded counters; evaluator calls include attempts that raise."""
        return {'actual_model_runs':getattr(self,'_actual_model_runs',0),
                'cache_hits':getattr(self,'_inference_cache_hits',0)}

    def _can_cache_inference(self):
        model=self.model
        if type(model) is RustModel:
            return (model is getattr(self,'_cache_native_model',None) and
                    model.cache_token is not None and model.cache_token==self._cache_native_token and
                    getattr(model.run_image,'__func__',None) is _NATIVE_IMAGE and
                    getattr(model.run_image,'__self__',None) is model)
        if (model is not getattr(self,'_cache_model',None) or type(model) is not _MODEL_TYPE or
            getattr(model.run,'__func__',None) is not _MODEL_RUN or
            getattr(model.run,'__self__',None) is not model or
            preprocess_image is not _PREPROCESS or legacy_tvm.conv_valid is not _CONV or
            legacy_tvm.pool2 is not _POOL):
            return False
        if (model._operators is not self._cache_operators or
            model.inference_backend != self._cache_inference_backend or
            self.inference_backend != self._cache_inference_backend):
            return False
        try:
            if len(model.params)!=len(self._cache_parameters):return False
            for name,value,shape,dtype,strides in self._cache_parameters:
                if (model.params.get(name) is not value or value.flags.writeable or
                    value.shape!=shape or value.dtype!=dtype or value.strides!=strides):
                    return False
            return _model_structure(model)==self._cache_structure
        except (AttributeError,TypeError,ValueError,OverflowError):
            return False

    def infer(self,image):
        # Wearable callbacks can reuse a slower camera's latest image. Only
        # reuse the pure CNN result; process_image still advances expression
        # history for every callback and its current per-eye validity flags.
        cacheable=(type(image) is np.ndarray and image.dtype==np.uint8 and
                   image.shape==(100,200) and self._can_cache_inference())
        pixels=image.tobytes() if cacheable else None
        if cacheable and pixels==self._cached_image:
            self._inference_cache_hits=getattr(self,'_inference_cache_hits',0)+1
            return self._cached_raw.copy()
        self._cached_image=None
        self._cached_raw=None
        if type(self.model) is RustModel:
            self._actual_model_runs=getattr(self,'_actual_model_runs',0)+1
            raw=self.model.run_image(image)[0]
        else:
            tensor=preprocess_image(image,'eye',backend=getattr(self,'inference_backend',None))
            self._actual_model_runs=getattr(self,'_actual_model_runs',0)+1
            raw=self.model.run(tensor)[0]
        if raw.shape!=(1,5):
            raise ValueError('Unexpected eye model output shape')
        if cacheable:
            self._cached_image=pixels
            self._cached_raw=raw[0].copy()
        return raw[0]

    def process_image(self,image,*,frame_sequence,timestamp_ms,
                      left_origin_valid,right_origin_valid):
        _int32(frame_sequence,'frame_sequence')
        _int32(timestamp_ms,'timestamp_ms')
        if type(left_origin_valid) is not bool or type(right_origin_valid) is not bool:
            raise ValueError('Supply explicit per-eye origin-validity booleans')
        return self.process_raw(self.infer(image),frame_sequence=frame_sequence,timestamp_ms=timestamp_ms,
                                left_origin_valid=left_origin_valid,right_origin_valid=right_origin_valid)

    def process_raw(self,raw,*,frame_sequence,timestamp_ms,left_origin_valid,right_origin_valid):
        """Advance this instance's history without evaluating or caching an image.

        A validated float32 snapshot lets callers share one inference result
        across independent trackers without sharing their mutable histories.
        """
        _int32(frame_sequence,'frame_sequence')
        _int32(timestamp_ms,'timestamp_ms')
        if type(left_origin_valid) is not bool or type(right_origin_valid) is not bool:
            raise ValueError('Supply explicit per-eye origin-validity booleans')
        raw=_raw_values(raw,5)
        # The postprocessor retains history between frames. If an unexpected
        # numerical failure occurs after it has started updating that history,
        # do not let a rejected frame corrupt subsequent direct tracker calls.
        memory=self.postprocessor.memory
        before=bytes(memory)
        try:
            processed=self.postprocessor.step(raw,left_origin_valid=left_origin_valid,
                                             right_origin_valid=right_origin_valid)
            if not np.isfinite(processed).all():
                raise ValueError('Nonfinite eye expression result; do not publish this frame')
            result=EyeExpressionResult(frame_sequence,timestamp_ms,left_origin_valid,right_origin_valid,
                                       tuple(float(x) for x in raw),
                                       tuple(float(x) for x in processed))
        except BaseException:
            memory[:]=before
            raise
        return result
