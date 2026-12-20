#!/usr/bin/env python3
"""Compare selected embedded OpenCL kernels with our CPU tensor operators.

Development oracle only: compiles hash-verified vendor kernel source into a
temporary CPU shared object. No Windows DLL is loaded by this tool or runtime.
Barrier-free kernels run work-items serially. Dense kernels are split into
serial phases at each barrier, retaining the original per-work-item storage.
Convolution kernels remain outside this oracle.
"""
import argparse
import ctypes as C
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

import numpy as np
from sranipal_linux.legacy_tvm import pool2
from sranipal_linux.legacy_tvm import LegacyModel
from sranipal_linux import eye_tracker,lip_tracker

DLL_HASHES={
    'eye':'450becd2af963d95d1901fbb1d6d20555fde53c7579ed7e93492b24525c7cc00',
    'lip':'2e95deb97eef97506ab1294e6e546d7a0ce855fcf488e175a0cce38b780eb354',
}
KERNEL_HASHES={
    'fuse_max_pool2d_kernel0':'11da25379ec69aeece01788240382dcf90f86ff74ac066c512b0515909929e65',
    'fuse_max_pool2d_1_kernel0':'ecaf1edd23944934f5f666ed145eacf68e9fa7129481d714b6c530a14b6f5fe1',
    'fuse_flatten_kernel0':'5baa90026d1d35b270df0d7cdb7bc58c9924859219b5bb1673c1f14b697ab3fd',
    'fuse_flatten_flatten_kernel0':'838b9120167e25a9aa89ec4ed46440a29d674de839bfc9b88d3fad40d80b6a72',
    'fuse_dense_kernel0':'15936cd81cfd62605c9f7868fdde7058791d7e0e63648f6b51fde72da49c1d67',
    'fuse_dense_relu_kernel0':'59c6390d1eb2b5e95adadf788265ef2c027959972f5140ab04d98bbbead2083f',
}

def kernel(blob,name):
    prefix=('__kernel void '+name+'(').encode()
    start=blob.find(prefix)
    if start<0 or blob.find(prefix,start+1)>=0:raise ValueError('Missing or duplicate kernel')
    end=blob.find(b'\n}',start)
    if end<0:raise ValueError('Unterminated kernel')
    raw=blob[start:end+2]
    if hashlib.sha256(raw).hexdigest()!=KERNEL_HASHES[name]:raise ValueError('Unexpected kernel source')
    return raw.decode('ascii')

def phase_dense(source,name):
    """Turn each barrier-delimited work-group phase into a 64-item loop."""
    body=source[source.index('{')+1:source.rindex('}')]
    for declaration in ('float tensor_rf[1];','__local float red_buf0[64];','__local float tensor1[1];'):
        if body.count(declaration)!=1:raise ValueError('Unexpected dense declaration')
        body=body.replace(declaration,'',1)
    body=body.replace('tensor_rf[0]','tensor_rf[local_id]').replace('__local ','')
    segments=body.split('barrier(CLK_LOCAL_MEM_FENCE);')
    if len(segments)!=8:raise ValueError('Unexpected dense barrier count')
    phases='\n'.join('for(local_id=0;local_id<64;local_id++) {\n'+segment+'\n}' for segment in segments)
    return ('void '+name+'(float *input0, float *input1, float *tensor, float *input2, int groups) {\n'
            'for(group_id=0;group_id<groups;group_id++) { float tensor_rf[64],red_buf0[64],tensor1[1];\n'
            +phases+'\n}}\n')

def verify(eye,lip,assets):
    sources={}
    for label,path in (('eye',eye),('lip',lip)):
        blob=Path(path).read_bytes()
        if hashlib.sha256(blob).hexdigest()!=DLL_HASHES[label]:raise ValueError('Unexpected '+label+' DLL')
        sources[label]={name:kernel(blob,name) for name in KERNEL_HASHES}
    if sources['eye']!=sources['lip']:raise AssertionError('Eye and lip kernels differ')
    preamble='''#include <stdbool.h>\n#include <math.h>\n#define __kernel\n#define __global\n#define max fmaxf\nstatic int group_id, local_id;\nstatic int get_group_id(int axis) { return group_id; }\nstatic int get_local_id(int axis) { return local_id; }\n'''
    wrappers='''
void run_pool0(float *in, float *out) { for(group_id=0;group_id<180;group_id++) for(local_id=0;local_id<256;local_id++) fuse_max_pool2d_kernel0(in,out); }
void run_pool1(float *in, float *out) { for(group_id=0;group_id<91;group_id++) for(local_id=0;local_id<256;local_id++) fuse_max_pool2d_1_kernel0(in,out); }
void run_flat500(float *in, float *out) { for(group_id=0;group_id<2;group_id++) for(local_id=0;local_id<256;local_id++) fuse_flatten_kernel0(out,in); }
void run_flat25600(float *in, float *out) { for(group_id=0;group_id<100;group_id++) for(local_id=0;local_id<256;local_id++) fuse_flatten_flatten_kernel0(out,in); }
'''
    with tempfile.TemporaryDirectory(prefix='sranipal-model-oracle-') as temp:
        source=Path(temp)/'oracle.c';library=Path(temp)/'oracle.so'
        simple=[source for name,source in sources['eye'].items() if 'dense' not in name]
        dense='\n'.join(phase_dense(sources['eye'][name],wrapper) for name,wrapper in
                        (('fuse_dense_kernel0','run_dense'),('fuse_dense_relu_kernel0','run_dense_relu')))
        source.write_text(preamble+'\n'.join(simple)+wrappers+dense)
        subprocess.run(['cc','-std=c11','-O2','-fPIC','-shared',str(source),'-o',str(library),'-lm'],check=True,capture_output=True)
        native=C.CDLL(str(library));ptr=C.POINTER(C.c_float)
        rng=np.random.default_rng(1108);count=0
        for name,shape in (('run_pool0',(1,20,96,96)),('run_pool1',(1,48,44,44)),
                           ('run_flat500',(1,500)),('run_flat25600',(1,64,20,20))):
            function=getattr(native,name);function.argtypes=[ptr,ptr];function.restype=None
            for mode in range(8):
                if mode==0:x=np.zeros(shape,dtype=np.float32)
                elif mode==1:x=np.linspace(-7,9,np.prod(shape),dtype=np.float32).reshape(shape)
                else:x=rng.normal(size=shape).astype(np.float32)
                expected=pool2(x) if name.startswith('run_pool') else x.reshape(1,-1)
                output=np.full(expected.size,np.nan,dtype=np.float32)
                function(x.ctypes.data_as(ptr),output.ctypes.data_as(ptr))
                if not np.array_equal(output.reshape(expected.shape),expected):
                    raise AssertionError(f'Original kernel mismatch: {name}, mode {mode}')
                count+=1
        dense_cases=0;max_error=0.
        model_hashes={}
        for label,graph,params,identity in (('eye','EyePrediction/00-0000.params_opencl.json','EyePrediction/00-0000.params_opencl.params',eye_tracker),
                                   ('lip','LPrediction/lip_opencl.json','LPrediction/lip_opencl.params',lip_tracker)):
            root=Path(assets)/'model';graph_path=root/graph;params_path=root/params
            hashes=[hashlib.sha256(path.read_bytes()).hexdigest() for path in (graph_path,params_path)]
            if hashes!=[identity.GRAPH_SHA256,identity.PARAMS_SHA256]:raise ValueError('Unexpected model graph or parameters')
            model_hashes[label]={'graph':hashes[0],'parameters':hashes[1]}
            model=LegacyModel(graph_path,params_path)
            for node in model.nodes:
                if node.get('attrs',{}).get('func_name') not in ('fuse_dense','fuse_dense_relu'):continue
                relu=node['attrs']['func_name']=='fuse_dense_relu'
                weights=model.params[model.nodes[node['inputs'][1][0]]['name']]
                bias=model.params[model.nodes[node['inputs'][2][0]]['name']]
                function=native.run_dense_relu if relu else native.run_dense
                function.argtypes=[ptr,ptr,ptr,ptr,C.c_int];function.restype=None
                for mode in range(3):
                    x=(np.zeros(weights.shape[1],dtype=np.float32) if mode==0 else
                       rng.uniform(-1,1,weights.shape[1]).astype(np.float32))
                    expected=x @ weights.T + bias
                    if relu:expected=np.maximum(expected,np.float32(0))
                    output=np.full(len(bias),np.nan,dtype=np.float32)
                    function(x.ctypes.data_as(ptr),weights.ctypes.data_as(ptr),output.ctypes.data_as(ptr),bias.ctypes.data_as(ptr),len(bias))
                    error=float(np.max(np.abs(output-expected)));max_error=max(max_error,error)
                    if not np.allclose(output,expected,rtol=1e-4,atol=1e-4):
                        raise AssertionError(f'Original dense mismatch: {label}, {node["name"]}, mode {mode}, max error {error}')
                    dense_cases+=1
    return {'artifact_sha256':DLL_HASHES,'model_sha256':model_hashes,'shared_kernel_sha256':KERNEL_HASHES,
            'rea_evidence_id':'ev_9cfbd8443f83289f02c65b8cbf6fa4b728d81f7ea9f5f0bc388de8d29ac6626e',
            'cases':count,'dense_cases':dense_cases,'dense_max_absolute_error':max_error,'kernel_names':list(KERNEL_HASHES),
            'method':'CPU execution of hash-verified original OpenCL source compiled as C; dense work-items run in barrier-delimited phases',
            'limits':'Synthetic finite tensors; dense uses supplied weights. Launch counts inferred from tensor shapes. Convolution, OpenCL driver, preprocessing and real images not verified.',
            'hardware_verified':False}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--eye',required=True);p.add_argument('--lip',required=True);p.add_argument('--assets',required=True);p.add_argument('--output',required=True)
    args=p.parse_args();result=verify(args.eye,args.lip,args.assets)
    Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
