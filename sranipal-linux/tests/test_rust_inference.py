"""Rust kernels: input layouts, original transforms, bounds and live-path owners."""
import ctypes as C
import os
from sranipal_linux.model_assets import asset_root
import sys
import unittest
from unittest.mock import Mock,patch
import numpy as np

from sranipal_linux.legacy_tvm import FormatError,LegacyModel,conv_valid,pool2,preprocess_image
from sranipal_linux.rust_inference import operators,default_library


@unittest.skipUnless(default_library().is_file(),'Build the Rust library to test inference')
class RustInferenceTests(unittest.TestCase):
    def test_preprocessing_float_bits_match_borders_seam_and_noncontiguous_images(self):
        rng=np.random.default_rng(771)
        for layout,size in (('eye',100),('lip',400)):
            yy,xx=np.indices((size,2*size))
            images=[rng.integers(0,256,(size,2*size),dtype=np.uint8),
                    (((xx//2+yy//3)%2)*255).astype(np.uint8),
                    ((xx+3*yy)%256).astype(np.uint8)]
            for image in images:
                for view in (image,image[:,::-1],np.asfortranarray(image)):
                    expected=preprocess_image(view,layout,backend='python')
                    with patch.dict(sys.modules,cv2=None):actual=preprocess_image(view,layout,backend='rust')
                    np.testing.assert_array_equal(actual.view(np.uint32),expected.view(np.uint32))
                    self.assertTrue(actual.flags.c_contiguous)

    def test_operators_match_independent_scalar_values_and_relu(self):
        rng=np.random.default_rng(882);ops=operators()
        for shape,kernel in (((2,2,5,6),(3,2,2,3)),((1,3,8,7),(4,3,3,2))):
            x=rng.normal(size=shape).astype(np.float32)
            weight=rng.normal(size=kernel).astype(np.float32);bias=rng.normal(size=kernel[0]).astype(np.float32)
            expected=conv_valid(x,weight,bias,backend='python')
            np.testing.assert_allclose(ops.convolution(x,weight,bias),expected,rtol=3e-6,atol=3e-6)
            np.testing.assert_allclose(ops.convolution(x,weight,bias,relu=True),np.maximum(expected,0),rtol=3e-6,atol=3e-6)
        for rows,features,outputs in ((1,7,4),(5,19,3)):
            x=rng.normal(size=(rows,features)).astype(np.float32)
            w=rng.normal(size=(outputs,features)).astype(np.float32);b=rng.normal(size=outputs).astype(np.float32)
            expected=np.array([[sum(float(x[r,k])*float(w[o,k]) for k in range(features))+float(b[o])
                                for o in range(outputs)] for r in range(rows)],dtype=np.float32)
            np.testing.assert_allclose(ops.dense(x,w,b),expected,rtol=3e-6,atol=3e-6)
        x=rng.normal(size=(2,3,8,12)).astype(np.float32)
        np.testing.assert_array_equal(ops.pooling(x),pool2(x,backend='python'))

    def test_readonly_unaligned_and_strided_tensors_are_snapshotted_correctly(self):
        rng=np.random.default_rng(92);ops=operators()
        x=rng.normal(size=(4,6)).astype(np.float32)[:,::2]
        w=rng.normal(size=(3,5)).astype(np.float32).T
        storage=bytearray(21);bias=np.ndarray((5,),dtype=np.float32,buffer=storage,offset=1)
        bias[:]=range(5);bias.setflags(write=False)
        before=x.copy(),w.copy(),bytes(storage)
        np.testing.assert_allclose(ops.dense(x,w,bias),x@w.T+bias,rtol=3e-6,atol=3e-6)
        np.testing.assert_array_equal(x,before[0]);np.testing.assert_array_equal(w,before[1])
        self.assertEqual(bytes(storage),before[2])

    def test_c_boundary_rejects_before_writing_and_supports_input_output_alias(self):
        fn=operators().library.srl_inference_operator
        dims=(C.c_uint32*3)(1,2,2)
        source=(C.c_float*4)(1,2,3,4);weight=(C.c_float*4)(1,0,0,1);bias=(C.c_float*2)(0,0)
        guard=(C.c_float*4)(77,88,99,111);out=C.byref(guard,4)
        args=(3,dims,3,0,source,2,weight,4,bias,2,out,2)
        before=bytes(guard)
        for index,value in ((0,0),(1,None),(2,7),(3,2),(4,None),(5,3),(6,None),(7,3),(8,None),(9,1),(10,None),(11,3),
                            (4,C.byref(source,1)),(10,C.byref(guard,1))):
            bad=list(args);bad[index]=value
            self.assertEqual(fn(*bad),1)
            self.assertEqual(bytes(guard),before)
        dims[0]=0xffffffff
        self.assertEqual(fn(*args),1);self.assertEqual(bytes(guard),before);dims[0]=1
        for position in (source,weight,bias):
            old=position[0];position[0]=float('nan')
            self.assertEqual(fn(*args),2);self.assertEqual(bytes(guard),before);position[0]=old
        source[0]=3e38;weight[0]=3e38
        self.assertEqual(fn(*args),2);self.assertEqual(bytes(guard),before)
        source[0]=1;weight[0]=1
        self.assertEqual(fn(*args),0);self.assertEqual(list(guard),[77,1,2,111])
        args=list(args);args[10]=source
        self.assertEqual(fn(*args),0);self.assertEqual(list(source),[1,2,3,4])
        # Pool does not dereference its empty weight/bias pointers.
        pd=(C.c_uint32*4)(1,1,2,2)
        self.assertEqual(fn(2,pd,4,0,source,4,None,0,None,0,out,1),0)
        self.assertEqual(guard[1],4)

    def test_preprocess_c_boundary_lengths_alignment_and_atomic_output(self):
        fn=operators().library.srl_inference_preprocess
        source=(C.c_ubyte*20000)();guard=(C.c_float*20002)(*([77]*20002));out=C.byref(guard,4)
        args=(1,source,20000,out,20000);before=bytes(guard)
        for index,value in ((0,0),(0,2),(1,None),(2,19999),(3,None),(3,C.byref(guard,1)),(4,19999)):
            bad=list(args);bad[index]=value
            self.assertEqual(fn(*bad),1);self.assertEqual(bytes(guard),before)
        self.assertEqual(fn(*args),0)
        self.assertEqual((guard[0],guard[-1]),(77,77));self.assertFalse(any(guard[1:-1]))

    def test_preflight_fails_before_model_loading_or_device_open(self):
        from sranipal_linux.eye_tracker import EyeTracker
        from sranipal_linux.lip_tracker import LipTracker
        from test_eye_service_cli import CliTests
        from sranipal_linux.eye_service_cli import _run_once
        for env,error in (({'SRANIPAL_LINUX_INFERENCE':'unknown'},ValueError),
                          ({'SRANIPAL_LINUX_INFERENCE':'rust','SRANIPAL_LINUX_RUST_LIBRARY':'/missing-inference.so'},OSError)):
            with patch.dict(os.environ,env):
                for tracker in (EyeTracker,LipTracker):
                    with self.assertRaises(error):tracker('/no-model-here')
                transport=Mock(side_effect=AssertionError('device opened'))
                with self.assertRaises(error):_run_once(CliTests().args(),transport_factory=transport)
                transport.assert_not_called()

    def test_real_models_use_rust_for_every_numeric_node_without_python_fallback(self):
        from sranipal_linux import legacy_tvm
        root=asset_root() / 'model'
        rng=np.random.default_rng(773)
        for folder,stem in (('EyePrediction','00-0000.params_opencl'),('LPrediction','lip_opencl')):
            gp,pp=root/folder/(stem+'.json'),root/folder/(stem+'.params')
            python=LegacyModel(gp,pp,backend='python');rust=LegacyModel(gp,pp,backend='rust')
            tensor=rng.random((1,2,100,100),dtype=np.float32)
            expected=python.run(tensor)[0]
            wrapped=Mock(wraps=rust._operators);rust._operators=wrapped
            with patch.dict(os.environ,SRANIPAL_LINUX_INFERENCE='invalid'),patch.object(
                    legacy_tvm,'conv_valid',side_effect=AssertionError('Python convolution')),patch.object(
                    legacy_tvm,'pool2',side_effect=AssertionError('Python pooling')):
                actual=rust.run(tensor)[0]
            self.assertEqual((wrapped.convolution.call_count,wrapped.pooling.call_count,wrapped.dense.call_count),(3,2,2))
            np.testing.assert_allclose(actual,expected,rtol=1e-4,atol=1e-4)
            self.assertFalse(wrapped.dense.call_args_list[0].kwargs['relu'])
            self.assertTrue(wrapped.dense.call_args_list[1].kwargs['relu'])

    def test_rust_tracker_selection_cache_and_mutation_invalidation(self):
        from sranipal_linux.eye_tracker import EyeTracker
        with patch.dict(os.environ,SRANIPAL_LINUX_INFERENCE='rust'):tracker=EyeTracker()
        image=np.zeros((100,200),dtype=np.uint8)
        with patch.dict(os.environ,SRANIPAL_LINUX_INFERENCE='invalid'),patch.dict(sys.modules,cv2=None):
            first=tracker.infer(image);again=tracker.infer(image.copy())
        np.testing.assert_array_equal(first,again)
        self.assertEqual(tracker.inference_cache_info,{'actual_model_runs':1,'cache_hits':1})
        tracker.model.params['fc6_10_bias']=tracker.model.params['fc6_10_bias'].copy()
        tracker.model.params['fc6_10_bias'][0]=10000
        changed=tracker.infer(image)
        self.assertNotEqual(first[0],changed[0])
        self.assertEqual(tracker.inference_cache_info['actual_model_runs'],2)
        tracker.model.params['fc6_10_bias'][0]=np.nan
        with self.assertRaises(FormatError):tracker.infer(image)

    def test_nonfinite_and_bad_shapes_do_not_produce_model_outputs(self):
        ops=operators()
        for function,args in ((ops.pooling,(np.zeros((1,1,3,4),np.float32),)),
                (ops.dense,(np.zeros((1,2),np.float32),np.zeros((1,3),np.float32),np.zeros(1,np.float32))),
                (ops.convolution,(np.zeros((1,2,2,2),np.float32),np.zeros((1,3,1,1),np.float32),np.zeros(1,np.float32))),
                (ops.pooling,(np.full((1,1,2,2),np.nan,np.float32),)),
                (ops.preprocess,(np.zeros((100,200),np.float32),'eye'))):
            with self.assertRaises(FormatError):function(*args)
