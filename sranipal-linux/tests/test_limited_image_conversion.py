import unittest
from sranipal_linux.limited_image_conversion import LimitedRegion,sample_limited_region
class LimitedConversionTests(unittest.TestCase):
    def test_samples_even_rows_and_columns_with_stride_and_offset(self):
        stride=208;offset=9
        data=bytes([99])*offset+b''.join(bytes((row+column)%256 for column in range(stride)) for row in range(200))
        result=sample_limited_region(data,LimitedRegion(1,200,200,stride,offset),bits_per_pixel=8)
        self.assertEqual(len(result),10000)
        self.assertEqual(result[0],0);self.assertEqual(result[1],2);self.assertEqual(result[100],2)
        self.assertEqual(result[-1],(198+198)%256)
    def test_invalid_region_or_truncated_buffer_is_rejected(self):
        data=bytes(40000)
        for region,bits in ((LimitedRegion(2,200,200,200,0),8),(LimitedRegion(0,100,200,200,0),8),
                            (LimitedRegion(0,200,200,199,0),8),(LimitedRegion(0,200,200,200,202),8),
                            (LimitedRegion(0,200,200,200,0),16)):
            with self.assertRaises(ValueError):sample_limited_region(data,region,bits_per_pixel=bits)

class SourcePairingTests(unittest.TestCase):
    def test_optional_freshness_expires_each_eye_before_pairing(self):
        from sranipal_linux.limited_image_conversion import LimitedImage,LimitedImageAssembler
        now=[0.];assembler=LimitedImageAssembler();assembler.configure_freshness(.5,clock=lambda:now[0])
        frame=lambda eye,n:LimitedImage(eye,n,0,bytes(10000))
        self.assertIsNone(assembler.push(frame(0,2)))
        now[0]=.6;self.assertIsNone(assembler.push(frame(1,2)))
        self.assertEqual(assembler.expired_pending_images,1)
        now[0]=.8;pair=assembler.push(frame(0,2))
        self.assertEqual(pair.arrival_times,(.8,.6))
        self.assertEqual(pair.first.eye_id,0);self.assertEqual(pair.second.eye_id,1)

    def test_freshness_rejects_bad_clock_without_mutating_pending(self):
        from sranipal_linux.limited_image_conversion import LimitedImage,LimitedImageAssembler
        now=[1.];assembler=LimitedImageAssembler();assembler.configure_freshness(1,clock=lambda:now[0])
        image=LimitedImage(0,2,0,bytes(10000));assembler.push(image)
        now[0]=float('nan')
        with self.assertRaises(ValueError):assembler.push(LimitedImage(1,2,0,bytes(10000)))
        self.assertEqual(assembler.pending[0],image)
        now[0]=.5;self.assertIsNone(assembler.push(LimitedImage(1,2,0,bytes(10000))))
        self.assertEqual(assembler.expired_pending_images,1)
        assembler.reset();self.assertEqual(assembler.pending_arrivals,[None,None])

    def fields(self,eye,sequence,seed=0):
        from sranipal_linux.limited_image_event import ImageField,ImageRegion,ImageFieldList
        pixels=bytes((i+seed)%256 for i in range(40000))
        region=ImageRegion(eye,0.,0.,(0,0,200,200,200,0))
        return (ImageField(1,123),ImageField(2,8),ImageField(4,sequence),
                ImageField(8,ImageFieldList(0,(region,))),ImageField(15,pixels))
    def test_fields_to_pair_and_eye_model(self):
        import numpy as np
        from sranipal_linux.limited_image_conversion import limited_image_from_fields,LimitedImageAssembler
        from sranipal_linux.eye_pipeline import EyePipeline
        from sranipal_linux.eye_measurements import sample_from_htc_callback
        assembler=LimitedImageAssembler()
        first=limited_image_from_fields(self.fields(0,100));second=limited_image_from_fields(self.fields(1,100,7))
        self.assertIsNone(assembler.push(first));pair=assembler.push(second)
        self.assertTrue(pair.same_frame);self.assertEqual(pair.packed().shape,(100,200))
        output=EyePipeline().process(pair.packed(),sample_from_htc_callback(bytes(252)),frame_sequence=100,timestamp_ms=1)
        self.assertEqual(output.frame_sequence,100)
        self.assertTrue(np.array_equal(pair.packed()[:,:100].ravel(),np.frombuffer(first.pixels,dtype=np.uint8)))
    def test_source_gate_keeps_frame_identity_visible(self):
        from sranipal_linux.limited_image_conversion import limited_image_from_fields,LimitedImageAssembler
        assembler=LimitedImageAssembler()
        self.assertIsNone(assembler.push(limited_image_from_fields(self.fields(0,1))))
        self.assertEqual(assembler.pending,[None,None])
        self.assertIsNone(assembler.push(limited_image_from_fields(self.fields(0,2))))
        pair=assembler.push(limited_image_from_fields(self.fields(1,3)))
        self.assertFalse(pair.same_frame)
        self.assertEqual((pair.first.source_frame,pair.second.source_frame),(2,3))
