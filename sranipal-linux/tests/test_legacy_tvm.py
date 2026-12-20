import json
from pathlib import Path
import struct
import tempfile
import unittest
import numpy as np
from sranipal_linux.model_assets import asset_root
from sranipal_linux.legacy_tvm import ARRAY_MAGIC, LIST_MAGIC, FormatError, LegacyModel, conv_valid, parse_params, pool2, preprocess_image

def blob(name='weight', shape=(2,3), values=None):
    data=np.arange(np.prod(shape),dtype='<f4').reshape(shape) if values is None else values
    key=name.encode()
    return (struct.pack('<QQQQ',LIST_MAGIC,0,1,len(key))+key+struct.pack('<QQQiiiBBH',1,ARRAY_MAGIC,0,1,0,len(shape),2,32,1)
            +struct.pack('<'+'q'*len(shape),*shape)+struct.pack('<q',data.nbytes)+data.tobytes())

class ReaderTests(unittest.TestCase):
    def test_roundtrip(self):
        result=parse_params(blob())
        self.assertTrue(result['weight'].flags.aligned)
        self.assertFalse(result['weight'].flags.writeable)
        np.testing.assert_array_equal(result['weight'],np.arange(6,dtype=np.float32).reshape(2,3))
    def test_truncation_and_trailing(self):
        data=blob()
        for end in [0,8,16,24,30,50,len(data)-1]:
            with self.subTest(end=end),self.assertRaises(FormatError):parse_params(data[:end])
        with self.assertRaises(FormatError):parse_params(data+b'x')
    def test_header_and_overflow(self):
        data=blob()
        with self.assertRaises(FormatError):parse_params(b'BADMAGIC'+data[8:])
        with self.assertRaises(FormatError):parse_params(data[:16]+struct.pack('<Q',2**63)+data[24:])
    def test_nonfinite(self):
        with self.assertRaises(FormatError):parse_params(blob(shape=(1,),values=np.array([np.nan],dtype=np.float32)))

    def test_replaced_parameters_are_checked_again_on_every_run(self):
        graph = {'nodes':[{'op':'null','name':'data'}, {'op':'null','name':'weight'}],
                 'attrs':{'shape':['list_shape',[[2,3],[2,3]]], 'dltype':['list_str',['float32','float32']]},
                 'node_row_ptr':[0,1,2], 'heads':[[1,0,0]]}
        with tempfile.TemporaryDirectory() as directory:
            graph_path, param_path = Path(directory)/'graph.json', Path(directory)/'weights.params'
            graph_path.write_text(json.dumps(graph))
            param_path.write_bytes(blob())
            model = LegacyModel(graph_path, param_path)
        tensor = np.zeros(model.input_shape, dtype=np.float32)
        original = model.params['weight']
        output, trace = model.run(tensor, trace=True)
        np.testing.assert_array_equal(output[0], original)
        self.assertEqual((trace[1]['min'], trace[1]['max']), (0., 5.))
        replacement = original.copy()
        model.params['weight'] = replacement
        model.run(tensor)
        replacement[0,0] = np.nan
        with self.assertRaisesRegex(FormatError, 'weight'):
            model.run(tensor)
        model.params['weight'] = original
        tensor[0,0] = np.inf
        with self.assertRaisesRegex(FormatError, 'input'):
            model.run(tensor)

class OperatorTests(unittest.TestCase):
    def test_conv_against_scalar_reference(self):
        rng=np.random.default_rng(12)
        x=rng.standard_normal((2,2,5,6),dtype=np.float32)
        w=rng.standard_normal((3,2,2,3),dtype=np.float32)
        b=rng.standard_normal(3,dtype=np.float32)
        actual=conv_valid(x,w,b);reference=np.empty((2,3,4,4),dtype=np.float32)
        for n in range(2):
            for o in range(3):
                for y in range(4):
                    for z in range(4):
                        reference[n,o,y,z]=np.sum(x[n,:,y:y+2,z:z+3]*w[o])+b[o]
        np.testing.assert_allclose(actual,reference,rtol=2e-6,atol=2e-6)
    def test_pool_locations(self):
        x=np.array([[[[1,2,8,0],[3,4,7,6],[9,5,2,3],[0,1,4,8]]]],dtype=np.float32)
        np.testing.assert_array_equal(pool2(x),np.array([[[[4,8],[9,8]]]],dtype=np.float32))
    def test_invalid_operator_shapes(self):
        with self.assertRaises(FormatError):pool2(np.zeros((1,1,3,4),dtype=np.float32))
        with self.assertRaises(FormatError):conv_valid(np.zeros((1,2,2,2),dtype=np.float32),np.zeros((1,3,1,1),dtype=np.float32),np.zeros(1,dtype=np.float32))

class PreprocessTests(unittest.TestCase):
    def test_eye_stereo_order_and_scale(self):
        image=np.hstack([np.full((100,100),51,np.uint8),np.full((100,100),204,np.uint8)])
        tensor=preprocess_image(image,'eye')
        self.assertEqual(tensor.shape,(1,2,100,100));self.assertEqual(tensor.dtype,np.float32)
        np.testing.assert_allclose(tensor[0,0],0.2,rtol=1e-6)
        np.testing.assert_allclose(tensor[0,1],0.8,rtol=1e-6)
    def test_lip_resizing_and_channels(self):
        image=np.hstack([np.zeros((400,400),np.uint8),np.full((400,400),255,np.uint8)])
        tensor=preprocess_image(image,'lip')
        self.assertEqual(tensor.shape,(1,2,100,100))
        np.testing.assert_array_equal(tensor[0,0],0)
        np.testing.assert_allclose(tensor[0,1],1,atol=1e-7)
    def test_caller_median_filter_suppresses_isolated_impulse(self):
        for layout,size in [('eye',100),('lip',400)]:
            with self.subTest(layout=layout):
                image=np.zeros((size,2*size),np.uint8)
                image[size//2,size//2]=255
                image[size//2,3*size//2]=255
                tensor=preprocess_image(image,layout)
                np.testing.assert_array_equal(tensor,0)
    def test_eye_median_uses_pixels_across_packed_view_boundary(self):
        import cv2
        rng=np.random.default_rng(103)
        image=rng.integers(0,256,(100,200),dtype=np.uint8)
        tensor=preprocess_image(image,'eye')
        row=50
        pixel=np.partition(image[row-2:row+3,97:102].reshape(-1),12)[12]
        self.assertEqual(tensor[0,0,row,99],np.float32(pixel)*np.float32(1./255.))
        # Filtering each eye after splitting would use a different border.
        separate=cv2.medianBlur(image[:,:100],5)
        self.assertTrue(np.any(separate[:,99]!=cv2.medianBlur(image,5)[:,99]))
    def test_reject_wrong_pixel_format(self):
        for image in [np.zeros((100,200,3),np.uint8),np.zeros((100,200),np.float32),np.zeros((100,201),np.uint8)]:
            with self.assertRaises(FormatError):preprocess_image(image,'eye')

class ActualArtifactTests(unittest.TestCase):
    root=asset_root()/'model'
    @unittest.skipUnless(root.exists(),'local proprietary artifacts absent')
    def test_models_shapes_finiteness_and_input_sensitivity(self):
        for folder,stem,outputs in [('EyePrediction','00-0000.params_opencl',5),('LPrediction','lip_opencl',30)]:
            with self.subTest(model=folder):
                model=LegacyModel(self.root/folder/(stem+'.json'),self.root/folder/(stem+'.params'))
                self.assertEqual(len(model.params),10)
                self.assertEqual(model.input_shape,(1,2,100,100))
                zero=model.run(np.zeros(model.input_shape,dtype=np.float32))[0]
                ramp=model.run(np.linspace(0,1,20000,dtype=np.float32).reshape(model.input_shape))[0]
                self.assertEqual(zero.shape,(1,outputs));self.assertTrue(np.isfinite(ramp).all())
                self.assertFalse(np.allclose(zero,ramp))
                with self.assertRaises(FormatError):model.run(np.zeros(model.input_shape,dtype=np.float64))
                with self.assertRaises(FormatError):model.run(np.zeros((1,100,100,2),dtype=np.float32))

if __name__=='__main__':unittest.main()
