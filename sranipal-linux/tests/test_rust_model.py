"""Native owned model boundary, lifetime, failure recovery and real graph checks."""
import ctypes as C
from concurrent.futures import ThreadPoolExecutor
import gc
import json
import os
from pathlib import Path
from sranipal_linux.model_assets import asset_root
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import weakref
import numpy as np
from sranipal_linux import legacy_tvm
from sranipal_linux.legacy_tvm import LegacyModel,FormatError,preprocess_image
from sranipal_linux.rust_library import default_library
from sranipal_linux.rust_model import RustModel,model_library

ROOT=asset_root() / 'model'
def paths(kind):
    folder,stem=('EyePrediction','00-0000.params_opencl') if kind=='eye' else ('LPrediction','lip_opencl')
    return ROOT/folder/(stem+'.json'),ROOT/folder/(stem+'.params')

@unittest.skipUnless(default_library().is_file(),'Build the Rust library first')
class RustModelTests(unittest.TestCase):
    def test_full_models_and_images_agree_with_python_without_python_graph_execution(self):
        rng=np.random.default_rng(871)
        for kind,size in [('eye',100),('lip',400)]:
            g,p=paths(kind);reference=LegacyModel(g,p,backend='python')
            image=rng.integers(0,256,(size,2*size),dtype=np.uint8)
            tensor=preprocess_image(image,kind,backend='python')
            expected=reference.run(tensor)[0]
            with patch.object(legacy_tvm,'read_params',side_effect=AssertionError('Python parsed weights')),patch.object(
                    LegacyModel,'run',side_effect=AssertionError('Python ran graph')),patch.dict(sys.modules,cv2=None):
                with RustModel(kind,g,p) as model:
                    actual=model.run(tensor)[0];image_result=model.run_image(image)[0]
                    np.testing.assert_allclose(actual,expected,atol=1e-4,rtol=1e-4)
                    np.testing.assert_array_equal(actual,image_result)
                    info=model.describe()
                    self.assertEqual(info['successful_runs'],2)
                    self.assertEqual(info['parameter_count'],12855785 if kind=='eye' else 12868310)
                    self.assertEqual(info['parameter_tensors'],10)
                    self.assertFalse(hasattr(model,'params'))
                    # Noncontiguous and unaligned input never creates an unaligned C borrow.
                    strided=np.empty((1,2,100,200),np.float32);strided[:,:,:,::2]=tensor
                    np.testing.assert_array_equal(model.run(strided[:,:,:,::2])[0],actual)
                    storage=bytearray(tensor.nbytes+1)
                    unaligned=np.ndarray(tensor.shape,np.float32,buffer=storage,offset=1);unaligned[:]=tensor
                    np.testing.assert_array_equal(model.run(unaligned)[0],actual)

    def test_invalid_inputs_recover_without_mutating_prior_output(self):
        with RustModel('eye',*paths('eye')) as model:
            x=np.zeros((1,2,100,100),np.float32);before=model.run(x)[0]
            frozen=before.copy()
            for bad in [x.astype(np.float64),x[:,:,:,:99],np.full_like(x,np.nan),np.full_like(x,np.finfo(np.float32).max)]:
                with self.assertRaises(FormatError):model.run(bad)
                np.testing.assert_array_equal(before,frozen)
            self.assertEqual(model.describe()['successful_runs'],1)
            np.testing.assert_array_equal(model.run(x)[0],frozen)
            with self.assertRaises(FormatError):model.run_image(np.zeros((99,200),np.uint8))
            with self.assertRaises(FormatError):model.run(x,trace=True)

    def test_closed_handles_and_finalizers_never_reuse_native_identity(self):
        lib=model_library(str(default_library()));m=RustModel('eye',*paths('eye'));handle=m._handle
        m.close();m.close();self.assertTrue(m.closed);self.assertIsNone(m.cache_token)
        with self.assertRaisesRegex(RuntimeError,'closed'):m.run(np.zeros(m.input_shape,np.float32))
        self.assertEqual(lib.srl_model_close(handle),5)
        m=RustModel('eye',*paths('eye'));self.assertNotEqual(m._handle,handle)
        handle=m._handle;ref=weakref.ref(m);del m;gc.collect()
        self.assertIsNone(ref());self.assertEqual(lib.srl_model_close(handle),5)

    def test_ffi_bounds_failed_output_and_input_output_aliasing(self):
        lib=model_library(str(default_library()))
        with RustModel('eye',*paths('eye')) as m:
            x=np.zeros(20000,np.float32);guard=np.full(7,71,np.float32);out=guard[1:6]
            args=[m._handle,x.ctypes.data,x.size,out.ctypes.data,5]
            for i,value,status in [(0,0,5),(1,None,1),(1,x.ctypes.data+1,1),(2,19999,1),(3,None,1),(3,out.ctypes.data+1,1),(4,4,1)]:
                bad=args.copy();bad[i]=value;self.assertEqual(lib.srl_model_run(*bad),status)
                np.testing.assert_array_equal(guard,np.full(7,71,np.float32))
            x[0]=np.nan;self.assertEqual(lib.srl_model_run(*args),2)
            np.testing.assert_array_equal(guard,np.full(7,71,np.float32))
            x[0]=0;self.assertEqual(lib.srl_model_run(*args),0)
            self.assertEqual((guard[0],guard[-1]),(71,71))
            self.assertEqual(lib.srl_model_run(m._handle,x.ctypes.data,x.size,x.ctypes.data,5),0)
            np.testing.assert_array_equal(x[:5],out)
            handle=C.c_uint64(991);graph=b'{}';params=b'bad'
            self.assertEqual(lib.srl_model_create(1,C.c_char_p(graph),len(graph),C.c_char_p(params),len(params),C.byref(handle)),6)
            self.assertEqual(handle.value,991)
            info=(C.c_uint64*8)(*([99]*8))
            self.assertEqual(lib.srl_model_info(0,info,8),5);self.assertEqual(list(info),[99]*8)

    def test_same_model_serializes_concurrent_requests(self):
        with RustModel('lip',*paths('lip')) as model:
            tensors=[np.full(model.input_shape,i/4,np.float32) for i in range(4)]
            expected=[model.run(x)[0] for x in tensors]
            with ThreadPoolExecutor(max_workers=4) as pool:
                actual=list(pool.map(lambda x:model.run(x)[0],tensors))
            for a,b in zip(actual,expected):np.testing.assert_array_equal(a,b)
            self.assertEqual(model.describe()['successful_runs'],8)
            # Bypass the adapter lock too: the native handle must serialize
            # its reusable workspaces even for independent C callers.
            def native_call(tensor):
                output=np.empty((1,30),np.float32)
                self.assertEqual(model._library.srl_model_run(model._handle,
                    tensor.ctypes.data,tensor.size,output.ctypes.data,output.size),0)
                return output
            with ThreadPoolExecutor(max_workers=4) as pool:
                actual=list(pool.map(native_call,tensors))
            for a,b in zip(actual,expected):np.testing.assert_array_equal(a,b)
            self.assertEqual(model.describe()['successful_runs'],12)

    def test_tracker_integration_caches_only_open_unchanged_native_model(self):
        from sranipal_linux.eye_tracker import EyeTracker
        from sranipal_linux.lip_tracker import LipTracker
        with patch.dict(os.environ,SRANIPAL_LINUX_INFERENCE='rust-model'):
            eye=EyeTracker();lip=LipTracker()
        try:
            image=np.zeros((100,200),np.uint8)
            with patch.dict(os.environ,SRANIPAL_LINUX_INFERENCE='invalid'),patch.dict(sys.modules,cv2=None):
                a=eye.infer(image);b=eye.infer(image)
                np.testing.assert_array_equal(a,b)
                b[:]=99;np.testing.assert_array_equal(eye.infer(image),a)
                self.assertEqual(eye.inference_cache_info,{'actual_model_runs':1,'cache_hits':2})
                image[:]=255;eye.infer(image)
                self.assertEqual(eye.model.describe()['successful_runs'],2)
                self.assertEqual(lip.predict_image(np.zeros((400,800),np.uint8)).shape,(30,))
                eye.model.close()
                with self.assertRaisesRegex(RuntimeError,'closed'):eye.infer(image)
        finally:eye.model.close();lip.model.close()

    def test_native_selection_fails_before_hardware_when_library_is_missing(self):
        from test_eye_service_cli import CliTests
        from sranipal_linux.eye_service_cli import _run_once
        from unittest.mock import Mock
        with patch.dict(os.environ,SRANIPAL_LINUX_INFERENCE='rust-model',SRANIPAL_LINUX_RUST_LIBRARY='/missing-native-model.so'):
            transport=Mock(side_effect=AssertionError('device opened'))
            with self.assertRaises(OSError):_run_once(CliTests().args(),transport_factory=transport)
            transport.assert_not_called()

    def test_standalone_cli_matches_model_and_rejects_wrong_identity(self):
        executable=Path(__file__).resolve().parents[1]/'rust/target/release/sranipal-model'
        if not executable.exists():self.skipTest('Build the standalone Rust model runner first')
        with tempfile.TemporaryDirectory() as tmp:
            image=np.random.default_rng(52).integers(0,256,(100,200),dtype=np.uint8)
            image_path=Path(tmp)/'eye.raw';image_path.write_bytes(image.tobytes())
            g,p=paths('eye')
            command=[str(executable),'--model','eye','--graph',str(g),'--params',str(p),'--image',str(image_path)]
            result=subprocess.run(command,capture_output=True,text=True,check=True)
            with RustModel('eye',g,p) as m:expected=m.run_image(image)[0][0]
            np.testing.assert_array_equal(np.array(json.loads(result.stdout)['output'],np.float32),expected)
            bad=command.copy();bad[2]='lip'
            result=subprocess.run(bad,capture_output=True,text=True)
            self.assertNotEqual(result.returncode,0);self.assertIn('Identity',result.stderr)
