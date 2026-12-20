#!/usr/bin/env python3
"""Measure each CPU inference backend in a fresh process, without device I/O.

Isolation avoids counting a previous NumPy/BLAS invocation's worker spin time
against Rust. These are synthetic preprocessing+inference timings, not a paced
camera/SDK benchmark. Original weights are read as data only.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def measure(assets,layout,backend,iterations):
    import numpy as np
    from sranipal_linux import eye_tracker,lip_tracker
    from sranipal_linux.legacy_tvm import preprocess_image
    from sranipal_linux.inference_backend import load_inference_model
    from sranipal_linux.rust_library import default_library
    from verify_preprocessing_reference import cases
    identity,folder,stem=((eye_tracker,'EyePrediction','00-0000.params_opencl') if layout=='eye' else
                          (lip_tracker,'LPrediction','lip_opencl'))
    gp=assets/'model'/folder/(stem+'.json');pp=assets/'model'/folder/(stem+'.params')
    digests=[hashlib.sha256(p.read_bytes()).hexdigest() for p in (gp,pp)]
    if digests!=[identity.GRAPH_SHA256,identity.PARAMS_SHA256]:raise ValueError('Unexpected model identity')
    model=load_inference_model(layout,gp,pp,backend=backend)
    samples=[(name,image) for kind,name,image in cases() if kind==layout]
    wall=[];cpu=[];load=list(os.getloadavg())
    for index in range(iterations+6):
        image=samples[index%len(samples)][1]
        start=time.perf_counter_ns();cpu_start=time.process_time_ns()
        if backend=='rust-model':model.run_image(image)
        else:model.run(preprocess_image(image,layout,backend=backend))
        dt=(time.perf_counter_ns()-start)/1e6;ct=(time.process_time_ns()-cpu_start)/1e6
        if index>=6:wall.append(dt);cpu.append(ct)
    stats=lambda values:{'median':float(np.median(values)),'p95':float(np.percentile(values,95)),
                         'minimum':min(values),'maximum':max(values)}
    return {'model':layout,'backend':backend,'iterations':iterations,'warmup':6,
            'wall_milliseconds':stats(wall),'process_cpu_milliseconds':stats(cpu),
            'load_average_before':load,'load_average_after':list(os.getloadavg()),
            'graph_sha256':digests[0],'params_sha256':digests[1],
            'rust_library_sha256':hashlib.sha256(default_library().read_bytes()).hexdigest() if backend!='python' else None,
            'OPENBLAS_NUM_THREADS':os.environ.get('OPENBLAS_NUM_THREADS'),
            'affinity_cpu_count':len(os.sched_getaffinity(0)),
            'inputs':[{'name':name,'sha256':hashlib.sha256(image.tobytes()).hexdigest()} for name,image in samples]}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assets',required=True,type=Path)
    parser.add_argument('--iterations',type=int,default=60)
    parser.add_argument('--blas-threads',type=int,default=2)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--worker-backend',choices=('python','rust','rust-model'),help=argparse.SUPPRESS)
    parser.add_argument('--layout',choices=('eye','lip'),help=argparse.SUPPRESS)
    args=parser.parse_args()
    if not 1<=args.iterations<=10000 or not 1<=args.blas_threads<=128:parser.error('Invalid measurement bounds')
    if args.worker_backend:
        if not args.layout:parser.error('Worker requires layout')
        print(json.dumps(measure(args.assets,args.layout,args.worker_backend,args.iterations)))
    else:
        if args.output is None:parser.error('--output is required')
        rows=[]
        for layout,backend in (('eye','python'),('eye','rust'),('eye','rust-model'),('lip','rust-model'),('lip','rust'),('lip','python')):
            command=[sys.executable,str(Path(__file__).resolve()),'--assets',str(args.assets.resolve()),
                     '--iterations',str(args.iterations),'--worker-backend',backend,'--layout',layout]
            result=subprocess.run(command,env=dict(os.environ,OPENBLAS_NUM_THREADS=str(args.blas_threads)),
                                  check=True,capture_output=True,text=True,timeout=180)
            rows.append(json.loads(result.stdout))
        report={'method':'One fresh process per backend/model; no cross-backend BLAS calls within a worker',
                'results':rows,'hardware_commands_sent':False,
                'limits':['Synthetic images; no acquisition, postprocessing, SDK publication or sustained cadence.',
                          'Sequential workers do not eliminate changing host load; process CPU time and load averages are reported.',
                          'The Python backend uses the specified BLAS thread count; the Rust backend has no BLAS or threading feature.']}
        args.output.write_text(json.dumps(report,indent=2)+'\n')
        print(json.dumps([{key:row[key] for key in ('model','backend','wall_milliseconds','process_cpu_milliseconds')}
                          for row in rows],indent=2))
