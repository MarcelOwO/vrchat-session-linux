"""Portable reader and CPU evaluator for the two SRanipal 1.3.1.1 TVM graphs.

This does not implement camera capture or tracking. Input preprocessing and the
meaning/order of outputs require separate binary/runtime evidence. Graph kernel
behavior is reconstructed from shapes and names; parity with vendor execution
has not been established. Models come from the local data directory.
The evaluator does not load vendor executables.

Serialization references (Apache TVM):
https://apache.googlesource.com/tvm/+/refs/heads/v0.13.0/include/tvm/runtime/ndarray.h
https://apache.googlesource.com/tvm/+/fb43fc85774b4d1e65a8ce7451fb09d00e648c45/src/runtime/graph_executor/graph_executor.cc
"""
from __future__ import annotations
import argparse
import hashlib
import json
import math
from pathlib import Path
import struct
import time
import numpy as np
from .inference_backend import create_inference_operators, inference_backend

LIST_MAGIC = 0xF7E58D4F05049CB7
ARRAY_MAGIC = 0xDD5E40F096B4A13F
MAX_FILE_BYTES = 512 * 1024 * 1024

class FormatError(ValueError):
    """Unsupported, inconsistent, or truncated graph/parameter data."""

class _Reader:
    def __init__(self, data: bytes):
        self.data = memoryview(data)
        self.pos = 0
    def take(self, n: int) -> memoryview:
        if n < 0 or n > len(self.data) - self.pos:
            raise FormatError(f'truncated parameters at offset {self.pos}, need {n} bytes')
        result = self.data[self.pos:self.pos+n]
        self.pos += n
        return result
    def unpack(self, fmt: str):
        result = struct.unpack(fmt, self.take(struct.calcsize(fmt)))
        return result[0] if len(result) == 1 else result
    def count(self, limit: int = 1024) -> int:
        count = self.unpack('<Q')
        if count > limit:
            raise FormatError(f'count {count} exceeds supported limit {limit}')
        return count

def read_params(path: str | Path) -> dict[str, np.ndarray]:
    """Read little-endian legacy TVM float32 NDArray list, rejecting ambiguity."""
    path = Path(path)
    if path.stat().st_size > MAX_FILE_BYTES:
        raise FormatError('parameter file exceeds 512 MiB limit')
    return parse_params(path.read_bytes())

def parse_params(data: bytes) -> dict[str, np.ndarray]:
    r = _Reader(data)
    if r.unpack('<Q') != LIST_MAGIC or r.unpack('<Q') != 0:
        raise FormatError('invalid NDArray list magic/reserved value')
    names = []
    for _ in range(r.count()):
        try:
            name = bytes(r.take(r.count(4096))).decode('utf-8')
        except UnicodeDecodeError as e:
            raise FormatError('parameter name is not UTF-8') from e
        if not name or name in names:
            raise FormatError('empty or duplicate parameter name')
        names.append(name)
    if r.count() != len(names):
        raise FormatError('parameter and name counts differ')
    result = {}
    for name in names:
        if r.unpack('<Q') != ARRAY_MAGIC or r.unpack('<Q') != 0:
            raise FormatError(f'invalid array header for {name}')
        device_type, device_id, ndim = r.unpack('<iii')
        code, bits, lanes = r.unpack('<BBH')
        if (device_type, device_id) != (1, 0):
            raise FormatError('only serialized CPU device 0 is supported')
        if (code, bits, lanes) != (2, 32, 1) or not 1 <= ndim <= 8:
            raise FormatError('only float32 tensors with 1..8 dimensions are supported')
        shape = struct.unpack('<' + 'q'*ndim, r.take(8*ndim))
        if any(dim <= 0 for dim in shape):
            raise FormatError('non-positive tensor dimension')
        expected = math.prod(shape)*4
        nbytes = r.unpack('<q')
        if nbytes != expected or nbytes > MAX_FILE_BYTES:
            raise FormatError(f'invalid tensor byte count for {name}')
        # TVM records can begin between float boundaries. Materialize a
        # separately owned immutable payload once, so BLAS can use it directly.
        array = np.frombuffer(bytes(r.take(nbytes)), dtype='<f4').reshape(shape)
        if not np.isfinite(array).all():
            raise FormatError(f'non-finite parameter values in {name}')
        result[name] = array
    if r.pos != len(data):
        raise FormatError('trailing bytes after parameter list')
    return result

def conv_valid(x: np.ndarray, weight: np.ndarray, bias: np.ndarray, *, backend=None) -> np.ndarray:
    """NCHW/OIHW cross-correlation, stride 1, no padding."""
    operators=create_inference_operators(backend)
    if operators is not None:return operators.convolution(x,weight,bias)
    if x.ndim != 4 or weight.ndim != 4 or x.shape[1] != weight.shape[1]:
        raise FormatError('invalid convolution dimensions')
    kh, kw = weight.shape[2:]
    if min(kh,kw) < 1 or x.shape[2] < kh or x.shape[3] < kw or bias.shape != (weight.shape[0],):
        raise FormatError('invalid convolution kernel/bias dimensions')
    patches = np.lib.stride_tricks.sliding_window_view(x, (kh,kw), axis=(2,3))
    n,c,h,w,_,_ = patches.shape
    columns = patches.transpose(0,2,3,1,4,5).reshape(n*h*w,c*kh*kw)
    y = columns @ weight.reshape(weight.shape[0],-1).T
    return (y + bias).reshape(n,h,w,weight.shape[0]).transpose(0,3,1,2)

def pool2(x: np.ndarray, *, backend=None) -> np.ndarray:
    """2x2 max-pooling, stride 2, no padding."""
    operators=create_inference_operators(backend)
    if operators is not None:return operators.pooling(x)
    if x.ndim != 4 or x.shape[2] % 2 or x.shape[3] % 2:
        raise FormatError('pool requires even spatial dimensions')
    n,c,h,w = x.shape
    return x.reshape(n,c,h//2,2,w//2,2).max(axis=(3,5))

def preprocess_image(image: np.ndarray, layout: str, *, backend=None) -> np.ndarray:
    """Prepare a grayscale stereo image using recovered v2 caller ROIs.

    Eye: 200x100, left ROI(0,0,100,100), right ROI(100,0,100,100).
    Lip: 800x400, ROI(0,0,400,400) and ROI(400,0,400,400).
    Caller operation: medianBlur kernel5 on the packed uint8 image.
    Wrapper operations: merge ROIs, INTER_CUBIC resize to100x100, convert
    CV_32FC2 with scale1/255, then split to NCHW. These are static binary
    observations; camera acquisition/orientation and vendor parity are untested.
    """
    operators=create_inference_operators(backend)
    if operators is not None:return operators.preprocess(image,layout)
    import cv2
    if layout not in ('eye','lip'):
        raise FormatError('layout must be eye or lip')
    size = 100 if layout=='eye' else 400
    if image.dtype != np.uint8 or image.shape != (size, size*2):
        raise FormatError(f'{layout} image must be uint8 grayscale {size*2}x{size}')
    filtered=cv2.medianBlur(image,5)
    merged=cv2.merge((filtered[:,:size],filtered[:,size:]))
    resized=cv2.resize(merged,(100,100),interpolation=cv2.INTER_CUBIC)
    # Match the CV_32F scale factor used by the installer OpenCV DLL.
    converted=resized.astype(np.float32)*np.float32(1.0/255.0)
    return np.ascontiguousarray(converted.transpose(2,0,1)[None,...])

class LegacyModel:
    """Narrow evaluator, rejecting graph operators outside the supplied models."""
    def __init__(self, graph: str | Path, params: str | Path, *, backend=None):
        # Direct LegacyModel users retain graph/parameter inspection. The
        # runtime factory selects RustModel for the full native path.
        selected=inference_backend(backend)
        self.inference_backend='rust' if selected=='rust-model' else selected
        self._operators=create_inference_operators(self.inference_backend)
        self.graph_path, self.params_path = Path(graph), Path(params)
        self.graph = json.loads(self.graph_path.read_text())
        self.params = read_params(self.params_path)
        # The loader already checked every float in these immutable byte
        # buffers. Callers may replace an entry in the public parameter map.
        self._loaded_params = self.params.copy()
        self.nodes = self.graph['nodes']
        self.shapes = self.graph['attrs']['shape'][1]
        self.row_ptr = self.graph['node_row_ptr']
        if len(self.nodes) > 100 or len(self.shapes) != len(self.nodes):
            raise FormatError('unsupported graph entry counts')
        if self.row_ptr != list(range(len(self.nodes)+1)):
            raise FormatError('only single-output nodes are supported')
        if any(dt != 'float32' for dt in self.graph['attrs']['dltype'][1]):
            raise FormatError('graph uses non-float32 tensors')
        nulls = {node['name'] for node in self.nodes if node['op']=='null'}
        if nulls != {'data',*self.params}:
            raise FormatError('graph parameters do not match the parameter file')
        for idx,node in enumerate(self.nodes):
            if node['name'] in self.params and tuple(self.shapes[idx]) != self.params[node['name']].shape:
                raise FormatError(f'parameter shape mismatch for {node["name"]}')
        self.input_shape = tuple(self.shapes[next(i for i,n in enumerate(self.nodes) if n['name']=='data')])
    def run(self, tensor: np.ndarray, trace: bool=False):
        x = np.asarray(tensor)
        if x.dtype != np.float32 or x.shape != self.input_shape or not np.isfinite(x).all():
            raise FormatError(f'input must be finite float32 {self.input_shape}')
        values, stats = [], []
        for idx,node in enumerate(self.nodes):
            check_finite = True
            if node['op']=='null':
                y = x if node['name']=='data' else self.params[node['name']]
                check_finite = y is not x and y is not self._loaded_params.get(node['name'])
            elif node['op']=='tvm_op':
                args=[]
                for entry in node['inputs']:
                    if len(entry)!=3 or entry[1:] != [0,0] or not 0<=entry[0]<idx:
                        raise FormatError('unsupported graph edge')
                    args.append(values[entry[0]])
                f=node['attrs']['func_name']
                if f.startswith('fuse_conv2d_relu'):
                    if len(args)!=3: raise FormatError('convolution arity')
                    y=(self._operators.convolution(*args,relu=True) if self._operators is not None else
                       np.maximum(conv_valid(*args,backend='python'),np.float32(0)))
                elif f.startswith('fuse_max_pool2d'):
                    if len(args)!=1: raise FormatError('pool arity')
                    y=self._operators.pooling(args[0]) if self._operators is not None else pool2(args[0],backend='python')
                elif f.startswith('fuse_flatten'):
                    if len(args)!=1: raise FormatError('flatten arity')
                    y=args[0].reshape(args[0].shape[0],-1)
                elif f in ('fuse_dense','fuse_dense_relu'):
                    if len(args)!=3: raise FormatError('dense arity')
                    if self._operators is not None:
                        y=self._operators.dense(*args,relu=f.endswith('_relu'))
                    else:
                        y=args[0] @ args[1].T + args[2]
                        if f.endswith('_relu'): y=np.maximum(y,np.float32(0))
                else: raise FormatError(f'unsupported graph function {f}')
            else: raise FormatError(f'unsupported graph op {node["op"]}')
            if y.shape!=tuple(self.shapes[idx]) or y.dtype!=np.float32 or (check_finite and not np.isfinite(y).all()):
                raise FormatError(f'computed tensor mismatch/non-finite at {node["name"]}')
            values.append(y)
            if trace: stats.append({'node':node['name'],'shape':list(y.shape),'min':float(y.min()),'max':float(y.max())})
        outputs=[]
        for head in self.graph['heads']:
            if len(head)!=3 or head[1:] != [0,0] or not 0<=head[0]<len(values):
                raise FormatError('unsupported output head')
            outputs.append(values[head[0]])
        return (outputs,stats) if trace else outputs
    def describe(self):
        return {'graph_sha256':hashlib.sha256(self.graph_path.read_bytes()).hexdigest(),
                'params_sha256':hashlib.sha256(self.params_path.read_bytes()).hexdigest(),
                'input_shape':list(self.input_shape),'parameters':{k:list(v.shape) for k,v in self.params.items()},
                'parameter_count':sum(v.size for v in self.params.values()),
                'heads':self.graph['heads'],'parity_with_vendor_runtime':'unverified',
                'inference_backend':self.inference_backend,
                'preprocessing':'prepared NCHW tensor or optional binary-derived v2 stereo grayscale ROI transform',
                'output_semantics':'unverified; raw model outputs only'}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--graph',required=True,type=Path)
    parser.add_argument('--params',required=True,type=Path)
    parser.add_argument('--input',type=Path,help='prepared float32 NCHW .npy tensor; pickle disabled')
    parser.add_argument('--image',type=Path,help='stereo grayscale image with v2 camera layout')
    parser.add_argument('--layout',choices=['eye','lip'],help='required for --image; selects recovered v2 ROIs')
    parser.add_argument('--synthetic',choices=['zeros','ones','ramp'],help='run synthetic input, not tracking data')
    args=parser.parse_args()
    model=LegacyModel(args.graph,args.params);result=model.describe()
    if sum(bool(v) for v in (args.input,args.image,args.synthetic)) > 1: parser.error('choose --input, --image or --synthetic')
    if args.image and not args.layout: parser.error('--image requires --layout')
    if args.layout and not args.image: parser.error('--layout requires --image')
    if args.input or args.image or args.synthetic:
        if args.image:
            import cv2
            image=cv2.imread(str(args.image),cv2.IMREAD_UNCHANGED)
            if image is None: parser.error('image could not be read')
            tensor=preprocess_image(image,args.layout)
            expected_outputs=5 if args.layout=='eye' else 30
            if model.shapes[model.graph['heads'][0][0]] != [1,expected_outputs]:
                parser.error('image layout and model output shape differ')
        elif args.input: tensor=np.load(args.input,allow_pickle=False)
        elif args.synthetic=='zeros': tensor=np.zeros(model.input_shape,dtype=np.float32)
        elif args.synthetic=='ones': tensor=np.ones(model.input_shape,dtype=np.float32)
        else: tensor=np.linspace(0,1,math.prod(model.input_shape),dtype=np.float32).reshape(model.input_shape)
        started=time.perf_counter();outputs,trace=model.run(tensor,trace=True)
        result.update({'input_source':str(args.input or args.image) if (args.input or args.image) else 'synthetic:'+args.synthetic,
                       'seconds':time.perf_counter()-started,'outputs':[x.tolist() for x in outputs], 'trace':trace})
    print(json.dumps(result,indent=2))

if __name__=='__main__':main()
