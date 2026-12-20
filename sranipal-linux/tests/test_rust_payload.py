"""Native event bounds, source-record provenance and session integration."""
import ctypes as C
from dataclasses import replace
import os
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from sranipal_linux.rust_library import default_library
from sranipal_linux.rust_payload import library,transform
from sranipal_linux.tobii_wearable import DecodeError,WearableField,decode_wearable_payload,wearable_native_record,wearable_callback_record
from sranipal_linux.tobii_foveated import foveated_native_record
from sranipal_linux.limited_image_event import ImageField,ImageFieldList,ImageRegion,ImageLed,decode_limited_image_fields
from sranipal_linux.image_collection import image_collection_from_fields
from sranipal_linux.limited_image_conversion import limited_image_from_fields,LimitedRegion,sample_limited_region

def typed(tag,data):return bytes([tag])+struct.pack('>I',len(data))+data
def uint(n,tag=2):return typed(tag,struct.pack('>I',n))
def packet(fields):return uint((len(fields)<<16)|0xbb8,5)+b''.join(uint(0x20bb9,5)+uint(k)+v for k,v in fields)
def image_fields(eye=0):
    return (ImageField(1,123456),ImageField(2,8),ImageField(4,2),
            ImageField(8,ImageFieldList(9,(ImageRegion(eye,0.,0.,(0,0,200,200,208,7)),))),
            ImageField(15,bytes(range(256))*164))

@unittest.skipUnless(default_library().is_file(),'Build the Rust library first')
class RustPayloadTests(unittest.TestCase):
    def test_skipped_containers_depth_and_field_count_limits(self):
        for backend in ('python','rust'):
            for depth in (0,1,63):
                data=packet([(999,uint(0x10000,5)*depth+typed(7,b'x')),(6,typed(3,struct.pack('>i',16777217)))])
                fields=decode_wearable_payload(data,backend=backend)
                self.assertEqual(fields,(WearableField(6,256.),))
            for depth in (64,65):
                with self.assertRaises(DecodeError):decode_wearable_payload(packet([(999,uint(0x10000,5)*depth+typed(7,b'x'))]),backend=backend)
            fields=[(6,typed(3,bytes(4)))]*256
            self.assertEqual(len(decode_wearable_payload(packet(fields),backend=backend)),256)
            with self.assertRaises(DecodeError):decode_wearable_payload(packet(fields+fields[:1]),backend=backend)
            with self.assertRaises(DecodeError):decode_wearable_payload(packet([(999,typed(5,b'bad'))]),backend=backend)

    def test_wire_limits_do_not_restrict_manual_projection_field_counts(self):
        fields=[WearableField(6,float(i)) for i in range(600)]
        self.assertEqual(wearable_native_record(fields,backend='python'),wearable_native_record(fields,backend='rust'))
        fields=(WearableField(2,2),WearableField(2,3),WearableField(800,object()))
        self.assertEqual(foveated_native_record(fields,backend='python'),foveated_native_record(fields,backend='rust'))
        for backend in ('python','rust'):
            with self.assertRaises(DecodeError):foveated_native_record([WearableField(2,True)],backend=backend)
            with self.assertRaises(DecodeError):wearable_native_record([WearableField(2,[1,2,3])],backend=backend)

    def test_duplicate_lists_leave_source_trailing_entries_and_own_blob(self):
        region=ImageRegion(1,.5,-.5,(1,2,3,4,5,6));led=ImageLed((1,2,3),.25)
        fields=(ImageField(8,ImageFieldList(999,(region,region))),ImageField(8,ImageFieldList(None,(region,))),
                ImageField(14,ImageFieldList(None,(led,led))),ImageField(14,ImageFieldList(0,())),
                ImageField(15,b'first'),ImageField(15,b'last'))
        py=image_collection_from_fields(fields,backend='python');rust=image_collection_from_fields(fields,backend='rust')
        self.assertEqual(py,rust);self.assertEqual(rust.blob,b'last')
        self.assertEqual(struct.unpack_from('<I',rust.record,0x20)[0],1)
        self.assertEqual(rust.record[0x24:0x48],rust.record[0x48:0x6c])
        self.assertEqual(struct.unpack_from('<I',rust.record,0x1a0)[0],0)
        self.assertNotEqual(rust.record[0x1a4:0x1b4],bytes(16))
        self.assertEqual(rust.record[0x5a0:0x5a4],bytes(4))

    def test_decode_accepts_64_regions_but_projection_is_bounded_to_ten(self):
        region=uint(0x932c8,5)+uint(0)+typed(3,bytes(4))*2+uint(0)*6
        for count in (10,11,64,65):
            data=packet([(8,uint(((count+1)<<16)|0x100,5)+uint(57)+region*count)])
            for backend in ('python','rust'):
                if count==65:
                    with self.assertRaises(DecodeError):decode_limited_image_fields(data,backend=backend)
                    continue
                fields=decode_limited_image_fields(data,backend=backend)
                self.assertEqual(fields[0].value.metadata,57)
                self.assertEqual(len(fields[0].value.items),count)
                if count>10:
                    with self.assertRaises(DecodeError):image_collection_from_fields(fields,backend=backend)
                else:self.assertEqual(len(image_collection_from_fields(fields,backend=backend).record),0x5a8)

    def test_callback_special_floats_and_untouched_bytes(self):
        # The original callback keeps signed zero and the exact payload of
        # both quiet and signaling NaNs. Stored results are binary32 words.
        cases = (
            (0, 0), (0x80000000, 0x80000000),
            (1, 1), (0x80000001, 0),
            (0x3f7fffff, 0x3f7fffff), (0x3f800000, 0x3f800000),
            (0x3f800001, 0x3f800000), (0x7f800000, 0x3f800000), (0xff800000, 0),
            (0x7f9aaf98, 0x7f9aaf98), (0xff9aaf98, 0xff9aaf98),
            (0x7fc00001, 0x7fc00001), (0xffc00001, 0xffc00001),
        )
        initial = bytes([0x5a]) * 252
        for index in range(len(cases)):
            raw = bytearray(208)
            expected = []
            for axis, source in enumerate((0x44, 0x48, 0x88, 0x8c)):
                bits, result = cases[(index + axis) % len(cases)]
                struct.pack_into('<I', raw, source, bits)
                expected.append(result)
            for backend in ('python', 'rust'):
                with self.subTest(index=index, backend=backend):
                    out = wearable_callback_record(raw, initial, backend=backend)
                    actual = [struct.unpack_from('<I', out, i)[0] for i in (0x50, 0x54, 0x98, 0x9c)]
                    self.assertEqual(actual, expected)
                    self.assertEqual(out[0xc8:0xf0], initial[0xc8:0xf0])

    def test_native_abi_failures_leave_output_and_length_untouched(self):
        lib=library();raw=packet([(6,typed(3,bytes(4)))])
        output=C.create_string_buffer(1024);C.memset(output,90,1024);written=C.c_size_t(991)
        args=[1,1,C.c_char_p(raw),len(raw),output,1024,C.byref(written)]
        for index,value,status in [(0,0,1),(1,0,1),(2,None,1),(4,None,1),(5,1,1),(6,None,1)]:
            bad=args.copy();bad[index]=value
            self.assertEqual(lib.srl_payload_transform(*bad),status)
            self.assertEqual(written.value,991);self.assertEqual(output.raw,b'Z'*1024)
        bad=args.copy();bad[3]-=1
        self.assertEqual(lib.srl_payload_transform(*bad),11)
        self.assertEqual(written.value,991);self.assertEqual(output.raw,b'Z'*1024)
        # Native bounds must reject overflow before indexing even without Python validation.
        invalid=struct.pack('<6Q',0,200,200,2**64-1,0,8)+bytes(40000)
        with self.assertRaises(DecodeError):transform(4,3,invalid)
        with self.assertRaises(DecodeError):transform(2,1,struct.pack('<I',0xffffffff))

    def test_native_abi_supports_aliasing_and_rejects_length_pointer_overlap(self):
        raw=packet([(6,typed(3,struct.pack('>i',-1)))])
        expected=transform(1,1,raw);buffer=C.create_string_buffer(1024);C.memmove(buffer,raw,len(raw));written=C.c_size_t()
        self.assertEqual(library().srl_payload_transform(1,1,buffer,len(raw),buffer,1024,C.byref(written)),0)
        self.assertEqual(buffer.raw[:written.value],expected)
        C.memmove(buffer,raw,len(raw));saved=buffer.raw
        self.assertEqual(library().srl_payload_transform(1,1,buffer,len(raw),buffer,1024,C.cast(buffer,C.POINTER(C.c_size_t))),1)
        self.assertEqual(buffer.raw,saved)

    def test_image_pixels_metadata_and_minimum_buffer_extent(self):
        fields=image_fields(1)
        a=limited_image_from_fields(fields,backend='python');b=limited_image_from_fields(fields,backend='rust')
        self.assertEqual(a,b);self.assertEqual((b.eye_id,b.source_frame,b.source_timestamp),(1,2,123456))
        region=LimitedRegion(0,200,200,200,201)
        for backend in ('python','rust'):
            self.assertEqual(len(sample_limited_region(bytes(40000),region,bits_per_pixel=8,backend=backend)),10000)
            for invalid in (replace(region,offset=202),replace(region,stride=2**64),replace(region,eye_id=True)):
                with self.assertRaises(DecodeError):sample_limited_region(bytes(40000),invalid,bits_per_pixel=8,backend=backend)
        # Missing provenance must be rejected even if zero-filled records look usable.
        for backend in ('python','rust'):
            with self.assertRaises(DecodeError):limited_image_from_fields(fields[1:],backend=backend)

    def test_session_retains_link_backend_and_partial_field_provenance(self):
        from sranipal_linux.eye_session import EyeSession,SessionState
        from sranipal_linux.tobii_protocol import ServiceMessage
        from sranipal_linux.tobii_link import UsbServiceMessage
        data=packet([(1,typed(6,struct.pack('>Q',123456))),(6,typed(3,struct.pack('>i',327680))),(15,uint(7))])
        event=UsbServiceMessage(1,ServiceMessage(0x53,0,0,0x505,0,data))
        results=[]
        for backend,opposite in [('python','rust'),('rust','python')]:
            with patch.dict(os.environ,SRANIPAL_LINUX_WIRE=opposite):
                session=EyeSession(SimpleNamespace(wire_backend=backend),response_profile='platform-service',streams=(0x505,),allow_partial_measurements=True)
                session.state=SessionState.STREAMING;session.subscribed=[0x505];session.time_sync.offset=0
                self.assertEqual(session.payload_backend,backend)
                sample=session.decode_timed_htc_sample(event)
                self.assertEqual(sample.source_fields,frozenset((1,6,15)))
                self.assertEqual(sample.verbose.left.validity,4)
                self.assertEqual(session.last_decoded_wearable_field_ids,[1,6,15]);results.append(sample)
        self.assertEqual(results[0],results[1])
