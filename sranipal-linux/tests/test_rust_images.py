import ctypes as C
import gc
import os
import struct
import unittest
import weakref
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from sranipal_linux.limited_image_conversion import LimitedImage,LimitedImageAssembler
from sranipal_linux.rust_images import library,OUTPUT

def image(eye=0,frame=2,timestamp=123,pixels=None):
    return LimitedImage(eye,frame,timestamp,bytes([eye])*10000 if pixels is None else pixels)

class RustImagesTests(unittest.TestCase):
    def assembler(self):
        a=LimitedImageAssembler(backend='rust');self.addCleanup(a.close);return a

    def test_backend_is_fixed_and_native_state_owns_pixels(self):
        with patch.dict(os.environ,{'SRANIPAL_LINUX_WIRE':'rust'}):a=self.assembler()
        self.assertIsInstance(a,LimitedImageAssembler)
        source=image();ref=weakref.ref(source);a.push(source);del source;gc.collect()
        self.assertIsNone(ref())
        with patch.dict(os.environ,{'SRANIPAL_LINUX_WIRE':'python'}),patch(
                'sranipal_linux.limited_image_conversion._sequence_gate',side_effect=AssertionError('Python gate ran')):
            pair=a.push(image(1,3));self.assertFalse(pair.same_frame)
            self.assertEqual(pair.first,image());self.assertEqual(pair.second,image(1,3))
        self.assertEqual(a.pending,[None,None]);self.assertEqual(a.previous_frame,2)

    def test_expiry_and_reset_preserve_configuration_and_statistics(self):
        a=self.assembler();now=[1.];a.configure_freshness(.5,clock=lambda:now[0])
        a.push(image());now[0]=1.500000001;self.assertIsNone(a.push(image(1)))
        self.assertEqual(a.expired_pending_images,1)
        now[0]=1.6;pair=a.push(image());self.assertEqual(pair.arrival_times,(1.6,1.500000001))
        a.reset();self.assertEqual(a.expired_pending_images,1);self.assertEqual(a.max_pending_age,.5)
        self.assertEqual(a.pending_arrivals,[None,None]);self.assertEqual(a.previous_frame,0)

    def test_input_and_clock_errors_do_not_expire_pending(self):
        for backend in ('python','rust'):
            a=LimitedImageAssembler(backend=backend)
            if backend=='rust':self.addCleanup(a.close)
            now=[1.];a.configure_freshness(.5,clock=lambda:now[0]);a.push(image())
            now[0]=10.
            for bad in (image(2),image(frame=True),image(timestamp=-1),image(timestamp=1<<64),
                        image(timestamp=True),image(pixels=bytes(9999)),object()):
                with self.assertRaises((ValueError,TypeError)):a.push(bad)
                self.assertEqual(a.pending,[image(),None]);self.assertEqual(a.expired_pending_images,0)
            for bad_time in (float('nan'),float('inf'),True,'1'):
                now[0]=bad_time
                with self.assertRaises(ValueError):a.push(image(1))
                self.assertEqual(a.pending,[image(),None]);self.assertEqual(a.expired_pending_images,0)

    def test_configuration_error_keeps_clock_and_state(self):
        a=self.assembler();clock=lambda:1.
        a.configure_freshness(.5,clock=clock);a.push(image())
        with self.assertRaises(RuntimeError):a.configure_freshness(2.,clock=lambda:2.)
        self.assertIs(a.arrival_clock,clock);self.assertEqual(a.max_pending_age,.5)
        a.reset()
        for maximum in (0,-1,True,float('nan'),float('inf'),'1'):
            with self.assertRaises(ValueError):a.configure_freshness(maximum)
        with self.assertRaises(TypeError):a.configure_freshness(1,clock=None)
        self.assertEqual(a.max_pending_age,.5)

    def test_c_capacity_errors_leave_state_output_and_length_intact(self):
        a=self.assembler();a.push(image());output=C.create_string_buffer(b'x'*OUTPUT);written=C.c_size_t(999)
        data=struct.pack('<IIQ',1,2,123)+bytes([1])*10000
        for capacity in (0,32,OUTPUT-1):
            self.assertEqual(library().srl_images_step(a._handle,1,0,C.c_char_p(data),len(data),output,capacity,C.byref(written)),1)
            self.assertEqual(output.raw,b'x'*OUTPUT+b'\0');self.assertEqual(written.value,999)
        self.assertEqual(a.pending,[image(),None]);self.assertIsNotNone(a.push(image(1)))

    def test_c_semantic_errors_and_overlapping_length_leave_state_intact(self):
        a=self.assembler();a.configure_freshness(.5,clock=lambda:1.);a.push(image())
        output=C.create_string_buffer(b'x'*OUTPUT);written=C.c_size_t(999)
        data=struct.pack('<IIQ',1,2,123)+bytes([1])*10000
        self.assertEqual(library().srl_images_step(a._handle,1,float('nan'),C.c_char_p(data),len(data),output,OUTPUT,C.byref(written)),12)
        self.assertEqual(written.value,999);self.assertEqual(output.raw,b'x'*OUTPUT+b'\0')
        self.assertEqual(library().srl_images_step(a._handle,1,1,C.c_char_p(data),len(data),output,OUTPUT,C.cast(output,C.POINTER(C.c_size_t))),1)
        self.assertEqual(output.raw,b'x'*OUTPUT+b'\0');self.assertEqual(a.pending,[image(),None])

    def test_c_input_output_alias_and_null_empty_input(self):
        a=self.assembler();a.push(image())
        buffer=C.create_string_buffer(OUTPUT);data=struct.pack('<IIQ',1,3,2**64-1)+bytes([1])*10000
        C.memmove(buffer,data,len(data));written=C.c_size_t()
        self.assertEqual(library().srl_images_step(a._handle,1,0,buffer,len(data),buffer,OUTPUT,C.byref(written)),0)
        self.assertEqual(written.value,OUTPUT);self.assertEqual(struct.unpack_from('<II',buffer.raw,24),(2,3))
        self.assertEqual(struct.unpack_from('<IIQ',buffer.raw,32+10024),(1,3,2**64-1))
        self.assertEqual(library().srl_images_step(a._handle,2,0,None,0,buffer,OUTPUT,C.byref(written)),0)
        self.assertEqual(written.value,32)

    def test_closed_handles_never_recur_and_finalizer_releases(self):
        a=self.assembler();handle=a._handle;a.close();a.close()
        with self.assertRaises(RuntimeError):a.push(image())
        self.assertEqual(library().srl_images_close(handle),5)
        b=LimitedImageAssembler(backend='rust');self.assertNotEqual(b._handle,handle)
        handle=b._handle;ref=weakref.ref(b);del b;gc.collect();self.assertIsNone(ref())
        self.assertEqual(library().srl_images_close(handle),5)

    def test_independent_streams_and_concurrent_close(self):
        def stream(seed):
            a=LimitedImageAssembler(backend='rust')
            try:
                for frame in range(2,202,2):
                    a.push(image(0,frame,seed));pair=a.push(image(1,frame,seed))
                    self.assertEqual(pair.first.source_timestamp,seed);self.assertEqual(pair.second.source_timestamp,seed)
            finally:a.close()
        with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(stream,range(8)))
        a=self.assembler();handle=a._handle
        def snapshot(_):
            output=C.create_string_buffer(OUTPUT);written=C.c_size_t()
            return library().srl_images_step(handle,3,0,None,0,output,OUTPUT,C.byref(written))
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures=[pool.submit(snapshot,i) for i in range(50)];a.close()
            self.assertTrue(all(f.result() in (0,5) for f in futures))

    def test_eye_session_uses_link_selection_not_environment(self):
        from sranipal_linux.eye_session import EyeSession
        from types import SimpleNamespace
        # A fake transport exposes no actual device methods to this constructor.
        link=SimpleNamespace(wire_backend='rust')
        with patch.dict(os.environ,{'SRANIPAL_LINUX_WIRE':'python'}):session=EyeSession(link,response_profile='platform-service')
        self.addCleanup(session.limited_images.close)
        self.assertEqual(session.limited_images.backend,'rust')
