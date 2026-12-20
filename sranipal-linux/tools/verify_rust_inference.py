#!/usr/bin/env python3
"""Compare Rust preprocessing/operators/models and optional original oracles.

Original kernels are compiled only into a temporary development oracle. The
Windows preprocessing harness uses its own temporary Wine prefix. No hardware
is opened and no running tracking service or VR application is controlled.
"""
import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import time
from unittest.mock import patch
import numpy as np

from sranipal_linux.legacy_tvm import LegacyModel,conv_valid,pool2,preprocess_image
from sranipal_linux.rust_inference import default_library


class CompareOperators:
    def __init__(self,operators):self.operators=operators;self.rows=[]
    def _compare(self,name,args,options):
        actual=getattr(self.operators,name)(*args,**options)
        if name=='convolution':expected=conv_valid(*args,backend='python')
        elif name=='pooling':expected=pool2(*args,backend='python')
        else:expected=args[0]@args[1].T+args[2]
        if options.get('relu'):expected=np.maximum(expected,np.float32(0))
        np.testing.assert_allclose(actual,expected,rtol=1e-4,atol=1e-4)
        self.rows.append({'operation':name,'shape':list(actual.shape),'relu':options.get('relu',False),
                          'max_absolute_error':float(np.max(np.abs(actual-expected)))})
        return actual
    def convolution(self,*args,**options):return self._compare('convolution',args,options)
    def pooling(self,*args,**options):return self._compare('pooling',args,options)
    def dense(self,*args,**options):return self._compare('dense',args,options)


def verify(assets,original_root,iterations):
    from verify_preprocessing_reference import cases,reference
    preprocessing=[];models=[];timing=[]
    samples=list(cases())
    for layout,name,image in samples:
        actual=preprocess_image(image,layout,backend='rust');expected=reference(image,layout)
        np.testing.assert_array_equal(actual.view(np.uint32),expected.view(np.uint32))
        preprocessing.append({'layout':layout,'case':name,'input_sha256':hashlib.sha256(image.tobytes()).hexdigest(),
                              'tensor_sha256':hashlib.sha256(actual.tobytes()).hexdigest(),
                              'compared_float_bits':actual.size,'mismatches':0})
    for layout,folder,stem in (('eye','EyePrediction','00-0000.params_opencl'),('lip','LPrediction','lip_opencl')):
        gp=assets/'model'/folder/(stem+'.json');pp=assets/'model'/folder/(stem+'.params')
        py=LegacyModel(gp,pp,backend='python');rust=LegacyModel(gp,pp,backend='rust')
        comparator=CompareOperators(rust._operators);rust._operators=comparator
        selected=[(name,image) for kind,name,image in samples if kind==layout]
        rows=[]
        for name,image in selected:
            tensor=preprocess_image(image,layout,backend='rust')
            expected=py.run(tensor)[0];actual=rust.run(tensor)[0]
            np.testing.assert_allclose(actual,expected,rtol=1e-4,atol=1e-4)
            rows.append({'case':name,'max_absolute_error':float(np.max(np.abs(actual-expected))),
                         'raw_outputs':actual.tolist()})
        models.append({'model':layout,'graph_sha256':hashlib.sha256(gp.read_bytes()).hexdigest(),
                       'params_sha256':hashlib.sha256(pp.read_bytes()).hexdigest(),
                       'raw_comparisons':rows,'layer_comparisons':comparator.rows})
        rust._operators=comparator.operators
        # Alternating order reduces drift; includes preprocessing plus inference,
        # excludes loading, acquisition, postprocessing and publication.
        times={'python':[],'rust':[]};cpu_times={'python':[],'rust':[]}
        load_before=list(os.getloadavg())
        for index in range(iterations+6):
            image=selected[index%len(selected)][1]
            for backend,model in ((('python',py),('rust',rust)) if index%2 else (('rust',rust),('python',py))):
                started=time.perf_counter_ns();cpu_started=time.process_time_ns()
                model.run(preprocess_image(image,layout,backend=backend))
                elapsed=(time.perf_counter_ns()-started)/1e6
                cpu_elapsed=(time.process_time_ns()-cpu_started)/1e6
                if index>=6:
                    times[backend].append(elapsed);cpu_times[backend].append(cpu_elapsed)
        timing.append({'model':layout,'measured_pairs':iterations,'warmup_pairs':6,
                       'milliseconds':{key:{'median':float(np.median(values)),'p95':float(np.percentile(values,95))}
                                       for key,values in times.items()},
                       'process_cpu_milliseconds':{key:{'median':float(np.median(values)),'p95':float(np.percentile(values,95))}
                                       for key,values in cpu_times.items()},
                       'load_average_before':load_before,'load_average_after':list(os.getloadavg())})
    report={'rust_library_sha256':hashlib.sha256(default_library().read_bytes()).hexdigest(),
            'preprocessing':preprocessing,'models':models,'paired_timing':timing,
            'cpu_affinity_count':len(os.sched_getaffinity(0)),'OPENBLAS_NUM_THREADS':os.environ.get('OPENBLAS_NUM_THREADS'),
            'rust_matrix_backend':'ndarray 0.17.2 / matrixmultiply 0.3.11; ndarray matrix-vector path for one row; no BLAS or threading feature',
            'hardware_commands_sent':False,'original_oracles':None,
            'limits':['Synthetic images only; physical accuracy and sustained live latency are not established.',
                      'Graph parsing, parameter loading, flatten views and runtime ownership remain Python.',
                      'Floating-point reduction orders differ; kernels/full outputs use 1e-4 absolute and relative tolerance.',
                      'Timing is local preprocessing+inference wall time, excludes model loading, device I/O, postprocessing and SDK publication.']}
    if original_root is not None:
        print('Paired timing complete; starting isolated original comparisons.',flush=True)
        from verify_windows_preprocessing import verify as windows_preprocessing
        from verify_model_convolutions import verify as model_oracle
        collecting=gc.isenabled();gc.disable()
        try:
            with patch.dict(os.environ,SRANIPAL_LINUX_INFERENCE='rust',SRANIPAL_LINUX_EYE_NUMERICS='rust',
                            SRANIPAL_LINUX_LIP_NUMERICS='rust'):
                prep=windows_preprocessing(original_root/'opencv_world310.dll')
                if any(row['mismatches'] for row in prep['cases']):raise AssertionError('Windows preprocessing differs')
                model=model_oracle(original_root/'model/EyePrediction/00-0000.params_opencl.dll',
                    original_root/'model/LPrediction/lip_opencl.dll',assets,
                    eye_postprocessor=original_root/'EyePredictionModule.dll',
                    lip_postprocessor=original_root/'LPredictionModule.dll')
        finally:
            if collecting:gc.enable()
        report['original_oracles']={'windows_preprocessing':prep,'model_and_sdk_sequences':model}
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--assets',type=Path,required=True)
    p.add_argument('--original-root',type=Path)
    p.add_argument('--iterations',type=int,default=60)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args()
    if not 1<=a.iterations<=10000:p.error('iterations must be 1..10000')
    result=verify(a.assets,a.original_root,a.iterations)
    a.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({'preprocessing_cases':len(result['preprocessing']),
                      'model_cases':sum(len(model['raw_comparisons']) for model in result['models']),
                      'layer_comparisons':sum(len(model['layer_comparisons']) for model in result['models']),
                      'original_oracles_verified':result['original_oracles'] is not None,
                      'paired_timing':result['paired_timing']},indent=2))
