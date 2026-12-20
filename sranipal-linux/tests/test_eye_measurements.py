import unittest
import struct
from sranipal_linux.eye_measurements import measurements_from_wearable,verbose_from_htc_callback,sample_from_htc_callback,verbose_from_wearable,htc_sample_from_wearable,engine_eye_from_service,engine_wearable_from_service,htc_callback_from_engine
from sranipal_linux.frames import Verbose
from sranipal_linux.tobii_wearable import WearableField,DecodeError

class EyeMeasurementTests(unittest.TestCase):
    def test_engine_eye_normalizes_flags_and_preserves_existing_padding(self):
        source=bytearray(72);struct.pack_into('<I',source,0,1);struct.pack_into('<I',source,0x10,2)
        struct.pack_into('<3f',source,4,1,2,3)
        output=engine_eye_from_service(source,bytes([0x5a])*72)
        self.assertEqual(output[:4],b'\x01\x5a\x5a\x5a')
        self.assertEqual(output[0x10:0x14],b'\x00\x5a\x5a\x5a')
        self.assertEqual(struct.unpack_from('<3f',output,4),(1.,2.,3.))

    def test_engine_callback_remaps_improvements_and_limits_count(self):
        source=bytearray(252);struct.pack_into('<I',source,0xf0,3)
        struct.pack_into('<3I',source,0xc8,0,4,9)
        output=engine_wearable_from_service(source,bytes([0x5a])*248)
        self.assertEqual(struct.unpack_from('<I',output,0xe8)[0],3)
        self.assertEqual(struct.unpack_from('<3I',output,0xc0),(1,5,0))
        self.assertEqual(output[0xcc:0xd0],b'\x5a'*4)
        struct.pack_into('<I',source,0xf0,11)
        with self.assertRaises(ValueError):engine_wearable_from_service(source)

    def test_engine_callback_expansion_restores_improvements_and_clock(self):
        service=bytearray(252);struct.pack_into('<QII',service,0,1000,7,8)
        struct.pack_into('<I',service,0xf0,2);struct.pack_into('<2I',service,0xc8,0,4)
        engine=engine_wearable_from_service(service)
        expanded=htc_callback_from_engine(engine,clock_offset=-10)
        self.assertEqual(struct.unpack_from('<QQII',expanded),(1000,990,7,8))
        self.assertEqual(struct.unpack_from('<I2I',expanded,0xd0),(2,0,4))
        self.assertEqual(sample_from_htc_callback(expanded[:252]).source_frame,7)

    def test_htc_metadata_uses_low_timestamp_word_before_division(self):
        record=bytearray(252)
        struct.pack_into('<Q',record,8,(123<<32)+4294967295)
        struct.pack_into('<I',record,0x10,0xffffffff)
        sample=sample_from_htc_callback(record)
        self.assertEqual(sample.source_timestamp_div1000,4294967)
        self.assertEqual(sample.source_frame,0xffffffff)
        self.assertEqual(bytes(sample.verbose),bytes(200))

    def test_full_htc_callback_preserves_unwritten_convergence_and_clears_validity(self):
        record=bytearray(252)
        struct.pack_into('<I3f',record,0xa8,1,1,2,3)
        struct.pack_into('<I3f',record,0xb8,2,.1,.2,.3)
        struct.pack_into('<I2I',record,0xd0,2,0,4)
        initial=Verbose()
        initial.combined.eye.validity=0xff
        initial.combined.convergence_valid=1
        initial.combined.convergence_mm=123
        output=verbose_from_htc_callback(record,initial)
        self.assertEqual(output.combined.eye.validity,0xe1)
        self.assertEqual(output.combined.eye.origin_mm.z,3)
        self.assertEqual(output.combined.convergence_valid,1)
        self.assertEqual(output.combined.convergence_mm,123)
        self.assertEqual(output.improvements.count,2)
        self.assertEqual(list(output.improvements.items)[:2],[0,4])

    def fields(self):
        values={1:123456,2:(1.,2.,3.),3:1,4:(.1,.2,.3),5:1,6:3.5,7:.5,
                8:(4.,5.,6.),9:0,10:(.4,.5,.6),11:1,12:-1.,13:-1.,
                16:(.2,.3),17:(.5,-1.)}
        return tuple(WearableField(k,v) for k,v in values.items())

    def test_complete_profile_reaches_named_measurements_without_assets(self):
        sample=measurements_from_wearable(self.fields())
        self.assertEqual(sample.source_timestamp,123456)
        self.assertEqual(sample.left.validity,31)
        self.assertEqual(sample.right.validity,2)
        self.assertEqual(sample.left.origin_mm.z,3.)
        self.assertEqual(sample.right.origin_mm.x,4.)
        self.assertEqual(sample.left.pupil_diameter_mm,3.5)
        self.assertEqual(sample.left.openness,.5)
        self.assertAlmostEqual(sample.left.pupil_position.x,.2)
        copy=sample.left
        copy.origin_mm.x=999
        self.assertEqual(sample.left.origin_mm.x,1.)

    def test_missing_measurements_are_not_fabricated_and_duplicates_follow_source_order(self):
        fields=self.fields()
        with self.assertRaises(DecodeError):measurements_from_wearable(fields[:-1])
        repeated=fields+(WearableField(1,987654),WearableField(6,7.25))
        sample=measurements_from_wearable(repeated)
        self.assertEqual(sample.source_timestamp,987654)
        self.assertEqual(sample.left.pupil_diameter_mm,7.25)
        verbose=verbose_from_wearable(repeated,allow_partial=True)
        self.assertEqual(verbose.source_timestamp,987654)
        self.assertEqual(verbose.verbose.left.pupil_diameter_mm,7.25)

    def test_wearable_composition_exposes_combined_and_improvements(self):
        extra={18:(.1,.2,.3),19:1,20:(5.,6.,7.),21:1,26:1,27:1}
        fields=self.fields()+tuple(WearableField(k,v) for k,v in extra.items())
        sample=verbose_from_wearable(fields)
        verbose=sample.verbose
        self.assertEqual(sample.source_timestamp,123456)
        self.assertEqual(verbose.left.validity,31)
        self.assertEqual(verbose.combined.eye.validity,3)
        self.assertEqual(verbose.combined.eye.origin_mm.z,7)
        self.assertAlmostEqual(verbose.combined.eye.direction.z,.3)
        self.assertFalse(verbose.combined.convergence_valid)
        self.assertEqual(verbose.improvements.count,2)
        self.assertEqual(list(verbose.improvements.items)[:2],[0,4])
        with self.assertRaises(DecodeError):verbose_from_wearable(fields[:-1])

    def test_partial_measurements_clear_only_unavailable_validity(self):
        extra={18:(.1,.2,.3),19:1,20:(5.,6.,7.),21:1,26:1,27:1}
        fields=self.fields()+tuple(WearableField(k,v) for k,v in extra.items())
        # Every missing input, including each half of a value/flag pair, must
        # clear exactly the affected SDK validity bit.
        groups=((2,'left',0),(3,'left',0),(4,'left',1),(5,'left',1),
                (6,'left',2),(7,'left',3),(16,'left',4),
                (8,'right',0),(9,'right',0),(10,'right',1),(11,'right',1),
                (12,'right',2),(13,'right',3),(17,'right',4),
                (20,'combined',0),(21,'combined',0),(18,'combined',1),(19,'combined',1))
        complete=verbose_from_wearable(fields).verbose
        baseline={'left':complete.left.validity,'right':complete.right.validity,'combined':complete.combined.eye.validity}
        for missing,side,bit in groups:
            partial=tuple(field for field in fields if field.field_id!=missing)
            with self.subTest(missing=missing):
                result=verbose_from_wearable(partial,allow_partial=True).verbose
                actual={'left':result.left.validity,'right':result.right.validity,'combined':result.combined.eye.validity}
                self.assertEqual(actual,{key:(value&~(1<<bit) if key==side else value) for key,value in baseline.items()})
        with self.assertRaises(DecodeError):verbose_from_wearable(tuple(f for f in fields if f.field_id!=1),allow_partial=True)
        duplicate=verbose_from_wearable(fields+(fields[0],),allow_partial=True)
        self.assertEqual(duplicate.verbose_bytes,verbose_from_wearable(fields,allow_partial=True).verbose_bytes)

    def test_convergence_is_separate_from_unchanged_htc_combined_fields(self):
        extra={18:(.1,.2,.3),19:1,20:(5.,6.,7.),21:1,26:1,27:1,28:1,29:12.5}
        fields=self.fields()+tuple(WearableField(k,v) for k,v in extra.items())
        sample=verbose_from_wearable(fields)
        self.assertEqual((sample.convergence.valid,sample.convergence.value,sample.convergence.source_timestamp),(True,12.5,123456))
        self.assertFalse(sample.verbose.combined.convergence_valid)
        without=tuple(f for f in fields if f.field_id!=29)
        self.assertIsNone(verbose_from_wearable(without).convergence)

    def test_callback_sample_composition_preserves_offset_and_frame(self):
        extra={14:999,15:456,18:(.1,.2,.3),19:1,20:(5.,6.,7.),21:1,26:0,27:0}
        fields=self.fields()+tuple(WearableField(k,v) for k,v in extra.items())
        sample=htc_sample_from_wearable(fields,clock_offset=544)
        self.assertEqual((sample.source_frame,sample.source_timestamp_div1000),(456,124))
        self.assertEqual(sample.verbose.combined.eye.origin_mm.z,7)
