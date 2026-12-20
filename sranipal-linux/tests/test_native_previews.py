import ctypes as C
import os
import tempfile
import unittest
from unittest.mock import patch
from sranipal_linux.frames import EyeDataV2,LipWire,publish

class PreviewTests(unittest.TestCase):
    def test_preview_availability_metadata_and_buffer_bounds(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        lib=C.CDLL(library);lib.Initial.argtypes=[C.c_int,C.c_void_p]
        for fn in (lib.SRanipalLinux_GetEyePreview,lib.SRanipalLinux_GetLipPreview):
            fn.argtypes=[C.c_void_p,C.c_int32,C.POINTER(C.c_int32),C.POINTER(C.c_int32)]
            fn.restype=C.c_int32
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,{'SRANIPAL_LINUX_FRAME_DIR':directory}):
            eye=EyeDataV2();eye.frame_sequence=7;eye.timestamp=19
            lip=LipWire();lip.frame=8;lip.time=20
            publish(eye);publish(lip)
            self.assertEqual(lib.Initial(2,None),0);self.assertEqual(lib.Initial(3,None),0)
            try:
                seq=C.c_int32(-1);stamp=C.c_int32(-1)
                eb=(C.c_ubyte*20008)(*([0xa5]*20008));lb=(C.c_ubyte*320008)(*([0xa5]*320008))
                self.assertEqual(lib.SRanipalLinux_GetEyePreview(eb,20000,C.byref(seq),C.byref(stamp)),13)
                self.assertEqual(lib.SRanipalLinux_GetLipPreview(lb,320000,C.byref(seq),C.byref(stamp)),13)
                self.assertEqual((seq.value,stamp.value),(-1,-1));self.assertEqual(bytes(eb[:8]),b'\xa5'*8)
                self.assertEqual(lib.SRanipalLinux_GetEyePreview(eb,19999,C.byref(seq),C.byref(stamp)),1)
                eye_image=bytes([17])*20000;lip_image=bytes([39])*320000
                publish(eye,eye_aux=bytes(224)+eye_image);publish(lip,preview=lip_image)
                self.assertEqual(lib.SRanipalLinux_GetEyePreview(eb,20000,C.byref(seq),C.byref(stamp)),0)
                self.assertEqual((seq.value,stamp.value),(7,19));self.assertEqual(bytes(eb[:20000]),eye_image)
                self.assertEqual(bytes(eb[20000:]),b'\xa5'*8)
                self.assertEqual(lib.SRanipalLinux_GetLipPreview(lb,320000,C.byref(seq),C.byref(stamp)),0)
                self.assertEqual((seq.value,stamp.value),(8,20));self.assertEqual(bytes(lb[:320000]),lip_image)
                self.assertEqual(bytes(lb[320000:]),b'\xa5'*8)
            finally:lib.Release(2);lib.Release(3)
