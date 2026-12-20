#!/usr/bin/env python3
"""Validate Rust-owned model loading/execution against Python and original kernels.

Entirely offline. Original DLLs are development-only oracle inputs, not loaded
by the Rust model. Runs the real eye/lip tracker integration in native mode.
"""
import argparse
from contextlib import ExitStack
import gc
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch
import numpy as np
from sranipal_linux.legacy_tvm import LegacyModel,preprocess_image
from sranipal_linux.rust_library import default_library
from sranipal_linux.rust_model import RustModel
from verify_preprocessing_reference import cases


def verify(assets,original_root=None):
    rows=[];original=None
    with ExitStack() as stack:
        models={}
        for kind,folder,stem in [('eye','EyePrediction','00-0000.params_opencl'),('lip','LPrediction','lip_opencl')]:
            g=assets/'model'/folder/(stem+'.json');p=g.with_suffix('.params')
            native=stack.enter_context(RustModel(kind,g,p));models[kind]=native
            reference=LegacyModel(g,p,backend='python')
            comparisons=[]
            for layout,name,image in cases():
                if layout!=kind:continue
                tensor=preprocess_image(image,kind,backend='python')
                expected=reference.run(tensor)[0]
                actual=native.run_image(image)[0]
                tensor_result=native.run(tensor)[0]
                np.testing.assert_allclose(actual,expected,atol=1e-4,rtol=1e-4)
                np.testing.assert_array_equal(actual,tensor_result)
                comparisons.append({'case':name,'input_sha256':hashlib.sha256(image.tobytes()).hexdigest(),
                    'max_absolute_error':float(np.max(np.abs(actual-expected))),
                    'image_tensor_bit_mismatches':int(np.count_nonzero(actual.view(np.uint32)!=tensor_result.view(np.uint32))),
                    'raw_outputs':actual.tolist()})
            rows.append({'model':kind,'graph_sha256':hashlib.sha256(g.read_bytes()).hexdigest(),
                         'params_sha256':hashlib.sha256(p.read_bytes()).hexdigest(),
                         'info':native.describe(),'comparisons':comparisons})
        if original_root is not None:
            from verify_model_convolutions import verify as oracle
            enabled=gc.isenabled();gc.disable()
            try:
                with patch.dict(os.environ,SRANIPAL_LINUX_INFERENCE='rust-model',SRANIPAL_LINUX_EYE_NUMERICS='rust',
                                SRANIPAL_LINUX_LIP_NUMERICS='rust'):
                    original=oracle(original_root/'model/EyePrediction/00-0000.params_opencl.dll',
                        original_root/'model/LPrediction/lip_opencl.dll',assets,
                        eye_postprocessor=original_root/'EyePredictionModule.dll',
                        lip_postprocessor=original_root/'LPredictionModule.dll',
                        evaluate_model=lambda kind,x:models[kind].run(x)[0])
            finally:
                if enabled:gc.enable()
    return {'rust_library_sha256':hashlib.sha256(default_library().read_bytes()).hexdigest(),
            'models':rows,'original_oracles':original,'hardware_commands_sent':False,
            'limits':['Synthetic images/tensors only; no optical or live performance validation.',
                      'Original GPU kernels run in a CPU development harness; not an OpenCL driver comparison.',
                      'Model tensor/image calls use Rust loading, ownership and execution; acquisition, tracker lifecycles and SDK remain hosted by Python.',
                      'Full output tolerance against reference: absolute and relative 1e-4; Rust image/tensor outputs must be bit-identical.']}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--assets',type=Path,required=True);p.add_argument('--original-root',type=Path)
    p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    result=verify(a.assets,a.original_root);a.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({'model_comparisons':sum(len(r['comparisons']) for r in result['models']),
                      'max_absolute_error':max(c['max_absolute_error'] for r in result['models'] for c in r['comparisons']),
                      'original_oracles':result['original_oracles'] is not None}))
