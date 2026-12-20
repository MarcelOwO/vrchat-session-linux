#!/usr/bin/env python3
"""Development-only CPU work-group oracle for original convolution kernels.

The exact hash-verified OpenCL source is compiled temporarily as C. Work-items
run as ucontext fibers, yielding at each original barrier; shared memory and
private stack state are preserved within each group. No Windows DLL is loaded.
"""
import argparse
from contextlib import contextmanager
import ctypes as C
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import time

import numpy as np
import pefile
from sranipal_linux import eye_tracker,lip_tracker
from sranipal_linux.legacy_tvm import LegacyModel,conv_valid
from verify_original_opencl_kernels import DLL_HASHES,KERNEL_HASHES,kernel,phase_dense

KERNELS={
 'fuse_conv2d_relu_kernel0':'ff6c23fe54711d93a0fd639d1d43fcf6b9f3f4e6a548d623d7717ab5f8a4b0be',
 'fuse_conv2d_relu_1_kernel0':'eb811ec06a9964b4012b19c0422920eb83d8d28ee66ed58e84a7a4fe662a52ef',
 'fuse_conv2d_relu_2_kernel0':'ca2d9e7e78f6113ed0994f1e66d8fd10d59e5d760807a36f9f5405d3dda39f20',
}
# In each tuple: grid z,y,x, then local z,y,x. The source wrapper loads
# these 64-bit values from .rdata into the TVM launch argument array.
CONFIGS=((1,16,24,20,1,4),(3,22,11,16,2,4),(2,20,4,32,1,5))
DATA_VAS=((0xf2b0,0xf2c0,0xf2d0),(0xf320,0xf330,0xf340),(0xf380,0xf390,0xf3a0))

def sources(blob):
    result=[]
    for name,digest in KERNELS.items():
        prefix=('__kernel void '+name+'(').encode();start=blob.find(prefix)
        if start<0 or blob.find(prefix,start+1)>=0:raise ValueError('Missing or duplicate convolution source')
        end=blob.find(b'\n}',start)
        raw=blob[start:end+2]
        if end<0 or hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('Unexpected convolution source')
        source=raw.decode('ascii')
        # All work-items share these arrays, whereas everything else remains
        # private to a fiber's stack. Sizes were verified by the source hash.
        declarations=re.findall(r'__local float (?:pad_temp_shared|input1_shared)\[\d+\];',source)
        if len(declarations)!=2:raise ValueError('Unexpected local storage')
        for decl in declarations:source=source.replace(decl,'',1)
        result.append(source)
    return result

PREAMBLE=r'''
#define _XOPEN_SOURCE 700
#include <ucontext.h>
#include <stdint.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>
#define __kernel
#define __global
#define __local
#define max fmaxf
#define CLK_LOCAL_MEM_FENCE 1
static float pad_temp_shared[160],input1_shared[1000];
static int group_ids[3],local_ids[3],local_sizes[3],current;
static ucontext_t scheduler, fibers[160];
static unsigned char stacks[160][16384];
static int finished[160];
static int get_group_id(int axis) { return group_ids[axis]; }
static int get_local_id(int axis) { return local_ids[axis]; }
static void barrier(int flags) { (void)flags; swapcontext(&fibers[current],&scheduler); }
'''
HARNESS=r'''
static float *arg_input,*arg_weight,*arg_output,*arg_bias;
static int which;
static void run_item(void) {
 if(which==0) fuse_conv2d_relu_kernel0(arg_input,arg_weight,arg_output,arg_bias);
 else if(which==1) fuse_conv2d_relu_1_kernel0(arg_input,arg_weight,arg_output,arg_bias);
 else fuse_conv2d_relu_2_kernel0(arg_input,arg_weight,arg_output,arg_bias);
 finished[current]=1;
}
int run_conv(int kernel,float *input,float *weight,float *output,float *bias,const int *grid,const int *local) {
 int count=local[0]*local[1]*local[2];
 if(count<1||count>160)return -1;
 which=kernel;arg_input=input;arg_weight=weight;arg_output=output;arg_bias=bias;
 memcpy(local_sizes,local,3*sizeof(int));
 for(group_ids[2]=0;group_ids[2]<grid[2];group_ids[2]++)
  for(group_ids[1]=0;group_ids[1]<grid[1];group_ids[1]++)
   for(group_ids[0]=0;group_ids[0]<grid[0];group_ids[0]++) {
    for(int i=0;i<160;i++)pad_temp_shared[i]=NAN;
    for(int i=0;i<1000;i++)input1_shared[i]=NAN;
    memset(finished,0,sizeof(finished));
    for(int i=0;i<count;i++) {
     if(getcontext(&fibers[i]))return -2;
     fibers[i].uc_stack.ss_sp=stacks[i];fibers[i].uc_stack.ss_size=sizeof(stacks[i]);
     fibers[i].uc_link=&scheduler;makecontext(&fibers[i],run_item,0);
    }
    int done=0,round=0;
    while(!done) {
     if(++round>1000)return -3;
     int total=0;
     for(current=0;current<count;current++) {
      if(finished[current])return -4;
      local_ids[0]=current%local_sizes[0];
      local_ids[1]=(current/local_sizes[0])%local_sizes[1];
      local_ids[2]=current/(local_sizes[0]*local_sizes[1]);
      if(swapcontext(&scheduler,&fibers[current]))return -5;
      total+=finished[current];
     }
     if(total && total!=count)return -6;
     done=(total==count);
    }
   }
 return 0;
}
'''

OTHER_SOURCE=r'''
#include <stdbool.h>
#include <math.h>
#define __kernel
#define __global
#define max fmaxf
static int group_id,local_id;
static int get_group_id(int axis){return group_id;}
static int get_local_id(int axis){return local_id;}
'''
OTHER_WRAPPERS=r'''
void run_pool0(float *in,float *out){for(group_id=0;group_id<180;group_id++)for(local_id=0;local_id<256;local_id++)fuse_max_pool2d_kernel0(in,out);}
void run_pool1(float *in,float *out){for(group_id=0;group_id<91;group_id++)for(local_id=0;local_id<256;local_id++)fuse_max_pool2d_1_kernel0(in,out);}
void run_flat500(float *in,float *out){for(group_id=0;group_id<2;group_id++)for(local_id=0;local_id<256;local_id++)fuse_flatten_kernel0(out,in);}
void run_flat25600(float *in,float *out){for(group_id=0;group_id<100;group_id++)for(local_id=0;local_id<256;local_id++)fuse_flatten_flatten_kernel0(out,in);}
'''

def verify_eye_images(assets, dll, model, reference_graph):
    from eye_oracle import EyeOracle
    from verify_preprocessing_reference import reference
    from sranipal_linux.eye_measurements import HtcCallbackSample
    from sranipal_linux.eye_pipeline import EyePipeline
    from sranipal_linux.frames import Verbose

    yy,xx=np.indices((100,200))
    images=[np.zeros((100,200),dtype=np.uint8)]
    for phase in range(3):
        pupil=(xx%100-38-11*phase)**2+(yy-48)**2 < 17**2
        lid=(yy<25+phase*6)|(yy>73-phase*4)
        images.append((210-170*pupil-30*lid).astype(np.uint8))
    images.append(np.random.default_rng(77).integers(0,256,(100,200),dtype=np.uint8))
    predictions=[reference_graph(model,reference(image,'eye')).reshape(5) for image in images]
    oracle=EyeOracle(dll)
    pipeline=EyePipeline(assets)
    maxima={'raw':0.,'processed':0.,'sdk':0.}
    visible_ranges=[]
    for frame_number in range(320):
        index=(frame_number//8)%len(images)
        measured=Verbose()
        measured.left.validity=int(16<=frame_number<280 or (frame_number//3)%2)
        measured.right.validity=(frame_number//5)%2
        sample=HtcCallbackSample(frame_number,frame_number*8,bytes(measured))
        frame,result=pipeline.process_with_result(images[index],sample,
            frame_sequence=frame_number,timestamp_ms=frame_number*8)
        processed=oracle.step(predictions[index],left_origin_valid=bool(measured.left.validity),
                              right_origin_valid=bool(measured.right.validity))
        visible=(frame.verbose.left.openness,frame.verbose.right.openness,frame.left_expression.wide,
                 frame.right_expression.wide,frame.left_expression.squeeze,frame.right_expression.squeeze,
                 frame.left_expression.frown,frame.right_expression.frown)
        visible_ranges.append(visible)
        for stage,actual,expected in (('raw',result.raw,predictions[index]),('processed',result.processed,processed),
                                      ('sdk',visible,processed[2:10])):
            error=float(np.max(np.abs(np.asarray(actual)-expected)))
            if not np.allclose(actual,expected,rtol=1e-4,atol=1e-4):
                raise AssertionError(f'Eye frame {frame_number} {stage} mismatch: {error}')
            maxima[stage]=max(maxima[stage],error)
        if frame.no_user!=int(processed[0]>0):
            raise AssertionError(f'Eye frame {frame_number} SDK presence byte mismatch')
    spans=np.ptp(visible_ranges,axis=0)
    if not np.all(spans[:6]>0):
        raise AssertionError('Sequence failed to vary both openness, wide and squeeze outputs')
    if np.any(np.asarray(visible_ranges)[:,6:]!=0):
        raise AssertionError('Unexpected nonzero SDK frown output on the reference sequence')
    return {'frames':len(visible_ranges),'sdk_field_spans':spans.tolist(),'distinct_images':len(images),'input_sha256':[hashlib.sha256(i.tobytes()).hexdigest() for i in images],
            'postprocessor_sha256':hashlib.sha256(Path(dll).read_bytes()).hexdigest(),'max_absolute_error':maxima,
            'reference':'OpenCV 3.1 source-derived preprocessing, shipped model kernels on CPU, original emulated eye postprocessor and SDK slot mapping',
            'scope':'Synthetic packed images and supplied gaze validity; no original OpenCL driver or hardware acquisition'}

def verify_lip_images(assets, dll, model, reference_graph):
    from lip_oracle import LipOracle
    from verify_preprocessing_reference import reference
    from sranipal_linux.lip_capture import FacialFrame

    y, x = np.indices((400, 800))
    images = [np.zeros((400, 800), dtype=np.uint8)]
    for radius in (18, 55, 90):
        mouth = ((x % 400 - 195 - 20 * (x // 400)) / 133)**2 + ((y - 203) / radius)**2 < 1
        images.append(np.where(mouth, 25, 180 + x // 16).astype(np.uint8))
    cases = [(image, swap) for image in images for swap in (False, True)]
    predictions = []
    for image, swap in cases:
        packed = np.roll(image, 400, axis=1) if swap else image
        predictions.append(reference_graph(model, reference(packed, 'lip')).reshape(30))
    tracker = lip_tracker.LipTrackerDual(assets)
    oracles = [LipOracle(dll, version) for version in (1, 2)]
    values = [[], []]
    maxima = [0., 0.]
    frames = 48 * len(cases)
    for index in range(frames):
        case = index // 48
        image, swap = cases[case]
        capture = FacialFrame(index, index * 16000000, image.tobytes())
        records = tracker.process_capture(capture, swap_halves=swap, frame_sequence=index, timestamp_ms=index*16)
        for j, record in enumerate(records):
            expected = np.asarray(oracles[j].step(predictions[case]))
            actual = np.asarray(record.weights)
            np.testing.assert_allclose(actual, expected, rtol=1e-4, atol=1e-4,
                                       err_msg=f'lip v{j+1} frame {index}')
            if (record.frame, record.time) != (index, index*16):
                raise AssertionError(f'Incorrect SDK metadata at frame {index}')
            maxima[j] = max(maxima[j], float(np.max(np.abs(actual - expected))))
            values[j].append(expected)
    varying = [np.flatnonzero(np.ptp(v, axis=0) > 1e-4).tolist() for v in values]
    if any(len(slots) < 3 for slots in varying):
        raise AssertionError('Synthetic sequence did not exercise both SDK outputs')
    return {'frames': frames, 'distinct_images': len(images), 'packing_modes': ['unchanged', 'swap_halves'],
            'postprocessor_sha256': hashlib.sha256(Path(dll).read_bytes()).hexdigest(),
            'input_sha256': [hashlib.sha256(image.tobytes()).hexdigest() for image in images],
            'versions': [{'version': j+1, 'weights': len(v[0]), 'varying_slots': varying[j],
                          'max_absolute_error': maxima[j]} for j, v in enumerate(values)],
            'reference': 'Source-derived preprocessing, shipped model kernels on CPU, emulated original v1/v2 postprocessors',
            'scope': 'Synthetic packed images and caller-supplied timestamps and sequence numbers'}

@contextmanager
def reference_kernels(artifacts):
    source_sets=[];other_sets=[]
    for label,path in artifacts:
        blob=Path(path).read_bytes()
        if hashlib.sha256(blob).hexdigest()!=DLL_HASHES[label]:raise ValueError('Unexpected model DLL')
        pe=pefile.PE(data=blob)
        for addresses,expected in zip(DATA_VAS,CONFIGS):
            actual=tuple(value for addr in addresses for value in struct.unpack('<QQ',pe.get_data(addr+(0x3010 if label=='lip' else 0),16)))
            if actual!=expected:raise ValueError(f'Unexpected {label} launch constants')
        source_sets.append(sources(blob))
        other_sets.append({name:kernel(blob,name) for name in KERNEL_HASHES})
    if any(s!=source_sets[0] for s in source_sets[1:]):raise ValueError('Eye and lip convolution sources differ')
    if any(s!=other_sets[0] for s in other_sets[1:]):raise ValueError('Eye and lip non-convolution sources differ')
    with tempfile.TemporaryDirectory(prefix='sranipal-conv-oracle-') as temp:
        source=Path(temp)/'oracle.c';lib=Path(temp)/'oracle.so'
        source.write_text(PREAMBLE+'\n'.join(source_sets[0])+HARNESS)
        subprocess.run(['cc','-std=c11','-O2','-fPIC','-shared',str(source),'-o',str(lib),'-lm'],check=True,capture_output=True)
        oracle=C.CDLL(str(lib));ptr=C.POINTER(C.c_float);iptr=C.POINTER(C.c_int)
        oracle.run_conv.argtypes=[C.c_int,ptr,ptr,ptr,ptr,iptr,iptr];oracle.run_conv.restype=C.c_int
        other=other_sets[0]
        other_c=Path(temp)/'other.c';other_so=Path(temp)/'other.so'
        simple=[value for name,value in other.items() if 'dense' not in name]
        dense='\n'.join(phase_dense(other[name],wrapper) for name,wrapper in
                        (('fuse_dense_kernel0','run_dense'),('fuse_dense_relu_kernel0','run_dense_relu')))
        other_c.write_text(OTHER_SOURCE+'\n'.join(simple)+OTHER_WRAPPERS+dense)
        subprocess.run(['cc','-std=c11','-O2','-fPIC','-shared',str(other_c),'-o',str(other_so),'-lm'],check=True,capture_output=True)
        other_lib=C.CDLL(str(other_so))
        for name in ('run_pool0','run_pool1','run_flat500','run_flat25600'):
            fn=getattr(other_lib,name);fn.argtypes=[ptr,ptr];fn.restype=None
        for name in ('run_dense','run_dense_relu'):
            fn=getattr(other_lib,name);fn.argtypes=[ptr,ptr,ptr,ptr,C.c_int];fn.restype=None
        def reference_graph(model,x):
            values=[];conv_index=0
            for idx,node in enumerate(model.nodes):
                if node['op']=='null':y=x if node['name']=='data' else model.params[node['name']]
                else:
                    args=[values[entry[0]] for entry in node['inputs']]
                    op=node['attrs']['func_name'];y=np.full(model.shapes[idx],np.nan,dtype=np.float32)
                    if op.startswith('fuse_conv2d_relu'):
                        config=CONFIGS[conv_index];grid=(C.c_int*3)(*reversed(config[:3]));local=(C.c_int*3)(*reversed(config[3:]))
                        status=oracle.run_conv(conv_index,*(array.ctypes.data_as(ptr) for array in (args[0],args[1],y,args[2])),grid,local)
                        if status:raise RuntimeError(f'Convolution scheduler failed: {status}')
                        conv_index+=1
                    elif op.startswith('fuse_max_pool2d'):
                        fn=other_lib.run_pool1 if op.endswith('_1') else other_lib.run_pool0
                        fn(args[0].ctypes.data_as(ptr),y.ctypes.data_as(ptr))
                    elif op.startswith('fuse_flatten'):
                        fn=other_lib.run_flat25600 if op=='fuse_flatten_flatten' else other_lib.run_flat500
                        fn(args[0].ctypes.data_as(ptr),y.ctypes.data_as(ptr))
                    elif op in ('fuse_dense','fuse_dense_relu'):
                        fn=other_lib.run_dense_relu if op.endswith('_relu') else other_lib.run_dense
                        fn(*(array.ctypes.data_as(ptr) for array in (args[0],args[1],y,args[2])),y.size)
                    else:raise ValueError('Unexpected graph operator')
                    if not np.isfinite(y).all():raise AssertionError(f'Nonfinite or unwritten reference output: {node["name"]}')
                values.append(y)
            return values[model.graph['heads'][0][0]]
        yield oracle, reference_graph

def verify(eye,lip,assets,eye_postprocessor=None,lip_postprocessor=None,*,evaluate_model=None):
    model_hashes={};records=[];trajectories=[];rng=np.random.default_rng(20261110)
    ptr=C.POINTER(C.c_float)
    with reference_kernels([('eye', eye), ('lip', lip)]) as (oracle, reference_graph):
        for label,graph,params,identity in (('eye','EyePrediction/00-0000.params_opencl.json','EyePrediction/00-0000.params_opencl.params',eye_tracker),
                                            ('lip','LPrediction/lip_opencl.json','LPrediction/lip_opencl.params',lip_tracker)):
            root=Path(assets)/'model';gp=root/graph;pp=root/params
            hashes=[hashlib.sha256(p.read_bytes()).hexdigest() for p in (gp,pp)]
            if hashes!=[identity.GRAPH_SHA256,identity.PARAMS_SHA256]:raise ValueError('Unexpected model assets')
            model_hashes[label]={'graph':hashes[0],'parameters':hashes[1]};model=LegacyModel(gp,pp)
            for index,node in enumerate(n for n in model.nodes if n.get('attrs',{}).get('func_name','').startswith('fuse_conv2d_relu')):
                in_shape=model.shapes[node['inputs'][0][0]]
                weights=model.params[model.nodes[node['inputs'][1][0]]['name']];bias=model.params[model.nodes[node['inputs'][2][0]]['name']]
                x=rng.uniform(0,1,in_shape).astype(np.float32)
                expected=np.maximum(conv_valid(x,weights,bias),np.float32(0));output=np.full(expected.shape,np.nan,dtype=np.float32)
                config=CONFIGS[index];grid=(C.c_int*3)(*reversed(config[:3]));local=(C.c_int*3)(*reversed(config[3:]))
                started=time.monotonic();status=oracle.run_conv(index,x.ctypes.data_as(ptr),weights.ctypes.data_as(ptr),output.ctypes.data_as(ptr),bias.ctypes.data_as(ptr),grid,local)
                if status:raise RuntimeError(f'Oracle scheduler failed: {status}')
                error=float(np.max(np.abs(expected-output)))
                if not np.isfinite(output).all() or not np.allclose(output,expected,rtol=1e-4,atol=1e-4):raise AssertionError(f'{label} {node["name"]} mismatch: {error}')
                records.append({'model':label,'layer':node['name'],'elements':output.size,'max_absolute_error':error,'seconds':round(time.monotonic()-started,3)})
            for mode in ('zero','ramp'):
                x=(np.zeros(model.input_shape,dtype=np.float32) if mode=='zero' else
                   np.linspace(0,1,np.prod(model.input_shape),dtype=np.float32).reshape(model.input_shape))
                expected=model.run(x)[0] if evaluate_model is None else evaluate_model(label,x);actual=reference_graph(model,x);error=float(np.max(np.abs(expected-actual)))
                if not np.allclose(actual,expected,rtol=1e-4,atol=1e-4):raise AssertionError(f'{label} {mode} full model mismatch: {error}')
                trajectories.append({'model':label,'input':mode,'input_sha256':hashlib.sha256(x.tobytes()).hexdigest(),
                                     'output_count':actual.size,'max_absolute_error':error})
            if label=='eye' and eye_postprocessor is not None:
                composed=verify_eye_images(assets,eye_postprocessor,model,reference_graph)
            if label=='lip' and lip_postprocessor is not None:
                lip_sequence=verify_lip_images(assets,lip_postprocessor,model,reference_graph)
    result={'dll_sha256':DLL_HASHES,'model_sha256':model_hashes,'kernel_sha256':KERNELS,'launch_configs_zyx':CONFIGS,
            'rea_launch_wrapper':'ev_826f986a24a160f2eb6932ff3cb4a270f35f342170d0f1ea44565d005e2657ca',
            'results':records,'full_model_trajectories':trajectories,'tolerance':{'absolute':1e-4,'relative':1e-4},
            'method':'CPU fibers execute hash-verified original source, yielding at original barriers; source launch constants checked in both DLLs',
            'limits':'Synthetic tensors only; no OpenCL driver, original preprocessing, real images or hardware.',
            'hardware_verified':False}
    if eye_postprocessor is not None:
        result['packed_eye_sequence']=composed
    if lip_postprocessor is not None:
        result['packed_lip_sequence']=lip_sequence
    return result

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--eye',required=True);p.add_argument('--lip',required=True);p.add_argument('--assets',required=True);p.add_argument('--output',required=True)
    p.add_argument('--eye-postprocessor',help='Also compare packed eye images through both sequential pipelines')
    p.add_argument('--lip-postprocessor',help='Also compare packed facial images through the legacy and modern SDK pipelines')
    a=p.parse_args();result=verify(a.eye,a.lip,a.assets,a.eye_postprocessor,a.lip_postprocessor);Path(a.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
