#!/usr/bin/env python3
"""Compare preprocessing with the OpenCV 3.1 source-derived CPU path.

This reference does not execute the supplied Windows OpenCV DLL. It models
5x5 replicate-border median, the exact 400-to-100 two-channel cubic sampling
pattern, x86 SSE rounding, and 8-bit to float32 scaling. The reference assumes
the source build selected that SSE path; other original backends are unknown.
"""
import argparse
import hashlib
import json
from pathlib import Path
import cv2
import numpy as np
from sranipal_linux.legacy_tvm import preprocess_image

def median5(image):
    padded=np.pad(image,2,mode='edge')
    height,width=image.shape
    windows=np.stack([padded[y:y+height,x:x+width] for y in range(5) for x in range(5)],axis=-1)
    return np.partition(windows,12,axis=-1)[...,12]

def reference(image,layout):
    size={'eye':100,'lip':400}[layout]
    if image.dtype!=np.uint8 or image.shape!=(size,2*size):raise ValueError('Unexpected image')
    filtered=median5(image)
    channels=np.stack((filtered[:,:size],filtered[:,size:]),axis=-1)
    if layout=='lip':
        # For a 4:1 resize the four taps are always at 4*n+[0,1,2,3].
        # OpenCV 3.1 cubic coefficient A=-0.75 yields these exact 11-bit
        # coefficients at fractional coordinate 0.5.
        coeff=(-192,1216,1216,-192)
        horizontal=[]
        for row in range(4):
            accum=np.zeros((100,100,2),dtype=np.int32)
            for col in range(4):
                accum+=channels[row::4,col::4].astype(np.int32)*coeff[col]
            horizontal.append(accum.astype(np.float32))
        # The original SSE2 implementation rounds floating-point results to
        # nearest/even before saturation. Preserve each float32 multiply and
        # addition; its intermediate rounding may affect half-way cases.
        terms=[horizontal[i]*np.float32(coeff[i]/(2048*2048)) for i in range(4)]
        total=((terms[0]+terms[1])+terms[2])+terms[3]
        channels=np.clip(np.rint(total),0,255).astype(np.uint8)
    return np.ascontiguousarray((channels.astype(np.float32)*np.float32(1./255.)).transpose(2,0,1)[None])

def cases():
    rng=np.random.default_rng(20261110)
    for layout,size in (('eye',100),('lip',400)):
        samples=[]
        samples.append(('zero',np.zeros((size,2*size),dtype=np.uint8)))
        yy,xx=np.indices((size,2*size))
        samples.append(('ramp',((xx+3*yy)%256).astype(np.uint8)))
        samples.append(('checkerboard',(((xx//3+yy//3)%2)*255).astype(np.uint8)))
        seam=np.zeros((size,2*size),dtype=np.uint8)
        seam[:,size-3:size+3]=np.tile(np.array([0,255,255,0,255,0],dtype=np.uint8),(size,1))
        samples.append(('seam',seam))
        for index in range(3):samples.append((f'random-{index}',rng.integers(0,256,(size,2*size),dtype=np.uint8)))
        for name,image in samples:
            yield layout, name, image

def verify():
    results=[]
    for layout,name,image in cases():
        expected=reference(image,layout);actual=preprocess_image(image,layout)
        mismatches=int(np.count_nonzero(expected.view(np.uint32)!=actual.view(np.uint32)))
        maximum=float(np.max(np.abs(expected-actual)))
        if mismatches:raise AssertionError(f'{layout} {name}: {mismatches} float-bit mismatches, max {maximum}')
        results.append({'layout':layout,'input':name,'sha256':hashlib.sha256(image.tobytes()).hexdigest(),
                        'output_float_bit_mismatches':mismatches,'max_absolute_error':maximum})
    return {'reference':'Independent scalar/vectorized model of OpenCV 3.1 source CPU/SSE path',
            'opencv_source_urls':['https://github.com/opencv/opencv/blob/3.1.0/modules/imgproc/src/imgwarp.cpp',
                                  'https://github.com/opencv/opencv/blob/3.1.0/modules/core/src/convert.cpp'],
            'linux_opencv_version':cv2.__version__,'cases':results,
            'limitations':'No original Windows DLL execution; OpenCV build/backend selection, original runtime, real images, camera ordering and hardware remain unverified.',
            'hardware_verified':False}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',required=True)
    args=parser.parse_args();result=verify();Path(args.output).write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result,indent=2))
