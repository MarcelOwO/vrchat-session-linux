import io
import json
import struct
import unittest
from sranipal_linux.readout import iter_readout
from sranipal_linux.tobii_link import wrap_service_message

def typed(tag,value):return bytes([tag])+struct.pack('>I',len(value))+value
def uint(value,tag=2):return typed(tag,struct.pack('>I',value))

def wearable_message():
    data=uint((15<<16)|0xbb8,5)
    for identity in (1,2,3,4,5,6,7,8,9,10,11,12,13,16,17):
        data+=uint(0x20bb9,5)+uint(identity)
        if identity==1:data+=typed(6,struct.pack('>Q',123456789))
        elif identity in (2,4,8,10):data+=uint(0x31f42,5)+typed(3,struct.pack('>i',65536))*3
        elif identity in (6,7,12,13):data+=typed(3,struct.pack('>i',32768))
        elif identity in (16,17):data+=uint(0x21f40,5)+typed(4,struct.pack('>q',2**41))*2
        else:data+=uint(1)
    return struct.pack('>6I',0x53,0,0,0x505,0,len(data)+2)+b'\0\0'+data

class ReadoutTests(unittest.TestCase):
    def test_foveated_raw_fields_are_exposed_without_guessed_meanings(self):
        data=uint((2<<16)|0xbb8,5)+uint(0x20bb9,5)+uint(2)+uint(10)+uint(0x20bb9,5)+uint(2)+uint(11)
        inner=struct.pack('>6I',0x53,0,0,0x509,0,len(data)+2)+b'\0\0'+data
        for format,mode,raw in (('service',None,inner),('usb','total',wrap_service_message(inner,length_mode='total'))):
            sample=list(iter_readout(io.BytesIO(raw),format=format,length_mode=mode))[0]
            self.assertEqual(sample['source'],'platform-wearable-foveated')
            self.assertEqual(sample['source_fields'],[{'id':2,'value':10},{'id':2,'value':11}])
            self.assertNotIn('left',sample)
            json.dumps(sample,allow_nan=False)
    def test_wearable_service_and_usb_readout_preserve_data_without_models(self):
        inner=wearable_message()
        for format,mode,raw in (('service',None,inner),('usb','total',wrap_service_message(inner,length_mode='total'))):
            output=list(iter_readout(io.BytesIO(raw),format=format,length_mode=mode))
            self.assertEqual(len(output),1)
            sample=output[0]
            self.assertEqual(sample['source_timestamp'],123456789)
            self.assertEqual(sample['left']['validity'],31)
            self.assertEqual(sample['right']['origin_mm'],[1,1,1])
            self.assertEqual(sample['left']['pupil_position'],[.5,.5])
            self.assertNotIn('expressions',sample)
            self.assertIsNone(sample['wearable_convergence'])
            self.assertEqual(sample['combined']['validity'],0)
            json.dumps(sample,allow_nan=False)

    def test_wearable_feedback_keeps_partial_field_provenance(self):
        for flags,codes,complete in (([],[],False),([(27,1)],[4],False),
                                     ([(26,0),(27,0)],[],True),([(26,1),(27,1)],[0,4],True)):
            data=bytearray(wearable_message()[26:])
            struct.pack_into('>I',data,5,((15+len(flags))<<16)|0xbb8)
            for identity,value in flags:
                data+=uint(0x20bb9,5)+uint(identity)+uint(value)
            message=struct.pack('>6I',0x53,0,0,0x505,0,len(data)+2)+bytes(2)+data
            sample,=iter_readout(io.BytesIO(message),format='service')
            self.assertEqual(sample['tracking_improvements'],codes)
            self.assertEqual(sample['tracking_improvement_fields_complete'],complete)
            self.assertEqual(sample['tracking_improvement_names'],[
                {0:'TRACKING_IMPROVEMENT_USER_POSITION_HMD',4:'TRACKING_IMPROVEMENT_INCREASE_EYE_RELIEF'}[c]
                for c in codes])

    def test_fragmented_platform_channel_replays_partial_wearable_and_feedback(self):
        from contextlib import redirect_stdout
        from pathlib import Path
        import tempfile
        from sranipal_linux.readout import main
        # Include only a timestamp, left pupil diameter, and eye-relief hint.
        data = uint((3<<16)|0xbb8,5)
        for key,value in ((1,typed(6,struct.pack('>Q',9000))),
                          (6,typed(3,struct.pack('>i',3*65536))), (27,uint(1))):
            data += uint(0x20bb9,5) + uint(key) + value
        inner = struct.pack('>6I',0x53,0,0,0x505,0,len(data)+2) + bytes(2) + data
        def envelope(mask, chunk):
            return struct.pack('<II', mask, len(chunk)+8) + chunk
        wire = envelope(4, inner[:10]) + envelope(2, wearable_message()) + envelope(5, inner[10:])
        with self.assertRaisesRegex(ValueError,'Incomplete'):
            list(iter_readout(io.BytesIO(wire), format='platform-usb', channel=2))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'in.bin'
            path.write_bytes(wire)
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main([str(path),'--format','platform-usb','--channel','2',
                                       '--allow-partial-measurements']),0)
        sample = json.loads(out.getvalue())
        self.assertEqual(sample['source_timestamp'],9000)
        self.assertEqual(sample['left']['validity'],4)
        self.assertEqual(sample['left']['pupil_diameter_mm'],3.)
        self.assertEqual(sample['right']['validity'],0)
        self.assertEqual(sample['tracking_improvements'],[4])
        self.assertFalse(sample['tracking_improvement_fields_complete'])
        with self.assertRaises(ValueError):
            list(iter_readout(io.BytesIO(wire[:-1]),format='platform-usb',channel=2,allow_partial=True))

    def test_sdk_replay_matches_streaming_runtime_with_initial_and_reused_images(self):
        from sranipal_linux.eye_runtime import EyeRuntime
        from sranipal_linux.eye_session import EyeSession, SessionState
        from sranipal_linux.readout import sdk_eye_values
        from sranipal_linux.tobii_link import UsbServiceMessage
        from sranipal_linux.tobii_protocol import decode_service_message
        from test_eye_service_integration import inner, event_image, event_wearable, FakeTransport
        records = [inner(0x53,0,0x505,event_wearable(100)),
                   inner(0x53,0,0x508,event_image(0)), inner(0x53,0,0x508,event_image(1)),
                   inner(0x53,0,0x505,event_wearable(101)), inner(0x53,0,0x505,event_wearable(102))]
        def envelope(body):
            return struct.pack('<II',4,len(body)+8) + body
        stream = b''.join(records)
        wire = envelope(stream[:37000]) + envelope(stream[37000:])
        for offset in (-1001, 2500):
            with self.subTest(offset=offset):
                session = EyeSession(FakeTransport(),response_profile='platform-service')
                session.state = SessionState.STREAMING
                session.subscribed = [0x505,0x508]
                session.time_sync.offset = offset
                expected = []
                with EyeRuntime(session,publisher=lambda frame:None) as runtime:
                    for data in records:
                        frame = runtime.consume(UsbServiceMessage(4, decode_service_message(data)))
                        if frame is not None:
                            expected.append(sdk_eye_values(frame))
                rows = list(iter_readout(io.BytesIO(wire),format='platform-usb',channel=2,sdk_clock_offset_us=offset))
                self.assertEqual([row['frame_sequence'] for row in rows],[100,101,102])
                self.assertEqual(rows[0]['images'],[])
                self.assertEqual([image['eye_id'] for image in rows[1]['images']],[0,1])
                self.assertEqual(rows[1]['images'],rows[2]['images'])
                for row, values in zip(rows, expected):
                    self.assertEqual({key:row[key] for key in values},values)

    def test_callback_feedback_codes_keep_order_duplicates_and_unknown_values(self):
        record=bytearray(252)
        struct.pack_into('<I7i',record,0xd0,7,4,3,-1,2,1,0,4)
        sample,=iter_readout(io.BytesIO(record),format='htc-callback')
        self.assertEqual(sample['tracking_improvements'],[4,3,-1,2,1,0,4])
        names=('INCREASE_EYE_RELIEF','IMAGE_QUALITY',None,'CALIBRATION_DIFFERENT_BRIGHTNESS',
               'CALIBRATION_CONTAINS_POOR_DATA','USER_POSITION_HMD','INCREASE_EYE_RELIEF')
        self.assertEqual(sample['tracking_improvement_names'],
                         ['TRACKING_IMPROVEMENT_'+name if name else None for name in names])

    def test_convergence_field_presence_and_device_validity_are_independent(self):
        original=wearable_message()
        for ids,expected in (((28,),None),((29,),None),
                             ((28,29),{'valid':False,'value':12.5,'source_timestamp':123456789})):
            with self.subTest(ids=ids):
                data=bytearray(original[26:])
                struct.pack_into('>I',data,5,((15+len(ids))<<16)|0xbb8)
                for field in ids:
                    value=uint(0) if field==28 else typed(3,struct.pack('>i',819200))
                    data+=uint(0x20bb9,5)+uint(field)+value
                message=struct.pack('>6I',0x53,0,0,0x505,0,len(data)+2)+bytes(2)+data
                sample,=iter_readout(io.BytesIO(message),format='service')
                self.assertEqual(sample['wearable_convergence'],expected)

    def test_htc_callback_readout_and_truncation(self):
        record=bytearray(252);struct.pack_into('<QQII',record,0,2**40+48,2**40+123456,42,0)
        sample=list(iter_readout(io.BytesIO(record),format='htc-callback'))[0]
        self.assertEqual(sample['source_frame'],42)
        self.assertEqual(sample['source_timestamp_div1000'],123)
        self.assertEqual(sample['wearable_source_timestamp'],2**40+48)
        self.assertEqual(sample['wearable_adjusted_timestamp'],2**40+123456)
        self.assertFalse(sample['convergence_valid'])
        self.assertEqual(sample['tracking_improvements'],[])
        with self.assertRaises(ValueError):list(iter_readout(io.BytesIO(record[:-1]),format='htc-callback'))

    def test_callback_cli_preserves_other_eye_and_next_frame_after_nonfinite_field(self):
        from contextlib import redirect_stdout
        from pathlib import Path
        import tempfile
        from sranipal_linux.readout import main
        record = bytearray(252)
        struct.pack_into('<I', record, 0x10, 71)
        struct.pack_into('<3f', record, 0x18 + 4, float('nan'), 20., -30.)
        struct.pack_into('<If', record, 0x18 + 0x20, 1, float('inf'))
        struct.pack_into('<I3f', record, 0x60 + 0x10, 1, 0., 0., 1.)
        next_record = bytearray(record)
        struct.pack_into('<I', next_record, 0x10, 72)
        struct.pack_into('<If', next_record, 0x18 + 0x20, 1, 3.75)
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as out:
            path = Path(directory)/'callback.bin'
            path.write_bytes(record + next_record)
            self.assertEqual(main([str(path), '--format', 'htc-callback']), 0)
        first, second = map(json.loads, out.getvalue().splitlines())
        self.assertEqual(first['left']['origin_mm'], [None, 20., -30.])
        self.assertEqual(first['left']['validity'], 4)
        self.assertIsNone(first['left']['pupil_diameter_mm'])
        self.assertEqual(first['right']['direction'], [0., 0., 1.])
        self.assertEqual(first['right']['validity'], 2)
        self.assertEqual(second['left']['pupil_diameter_mm'], 3.75)
        self.assertEqual((first['source_frame'], second['source_frame']), (71, 72))
