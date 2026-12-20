import ctypes as C
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import time
import unittest
from contextlib import redirect_stdout,redirect_stderr
from unittest.mock import patch
from sranipal_linux.frames import EyeDataV2,LipWire,LipWireV1,publish
from sranipal_linux.live_readout import LiveFrameError,read_live_frame,main

class LiveReadoutTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'native SDK test library not selected')
    def test_presence_field_availability_matches_both_sdk_polling_getters(self):
        from enrolled_sdk import ENROLLED_CONFIG
        from sranipal_linux.frames import EyeData

        sdk = C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        frame = EyeDataV2()
        frame.no_user, frame.frame_sequence = 1, 23
        frame.verbose.left.openness = .375
        legacy = struct.pack('<6f', 0., 0., .625, .5, 0., 0.) + bytes(20000)
        getters = (('eye', 2, EyeDataV2, sdk.GetEyeData_v2),
                   ('eye-v1', 0, EyeData, sdk.GetEyeData))
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
                'SRANIPAL_LINUX_FRAME_DIR': directory, 'SRANIPAL_LINUX_USER_CONFIG': str(ENROLLED_CONFIG)}):
            for kind, module, output_type, getter in getters:
                for wearable_only in (True, False):
                    aux = bytes(frame.verbose) + (b'' if wearable_only else legacy)
                    publish(frame, directory=directory, eye_aux=aux)
                    self.assertEqual(sdk.Initial(module, None), 0)
                    try:
                        fields = read_live_frame(kind, directory=directory).as_dict()
                        for seed in (0, 1):
                            output = output_type()
                            output.no_user = seed
                            self.assertEqual(getter(C.byref(output)), 0)
                            self.assertEqual((output.frame_sequence, output.verbose.left.openness),
                                             (fields['frame_sequence'], fields['left']['openness']))
                            if wearable_only:
                                self.assertIsNone(fields['no_user_raw'])
                                self.assertEqual(output.no_user, seed)
                            else:
                                self.assertEqual(fields['no_user_raw'], output.no_user)
                    finally:
                        sdk.Release(module)

    def test_wearable_frame_carries_measurements_and_marks_predictions_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            frame = EyeDataV2()
            frame.no_user = 1
            frame.verbose.left.openness = .625
            with self.assertRaises(ValueError):
                publish(frame,directory,eye_aux=bytes(200))
            publish(frame,directory,eye_aux=bytes(frame.verbose))
            for kind in ('eye','eye-v1'):
                sample = read_live_frame(kind,directory=directory)
                self.assertIsNone(sample.auxiliary)
                self.assertTrue(sample.wearable_only)
                self.assertEqual(sample.data.verbose.left.openness,.625)
                self.assertEqual(sample.data.no_user, 1)
                self.assertIsNone(sample.as_dict()['no_user_raw'])
                self.assertFalse(sample.as_dict()['eye_image_available'])
                if kind == 'eye':
                    self.assertIsNone(sample.as_dict()['left_expression'])
            with (Path(directory)/'eye.frame').open('r+b') as stream:
                stream.seek(-1, 2)
                stream.write(b'\x01')
            with self.assertRaises(LiveFrameError):
                read_live_frame('eye',directory=directory)

    def test_eye_and_lip_samples_preserve_data_without_exposing_images(self):
        with tempfile.TemporaryDirectory() as directory:
            eye=EyeDataV2();eye.frame_sequence=42;eye.timestamp=123;eye.verbose.left.validity=31
            eye.verbose.left.openness=.75;eye.verbose.left.direction.x=.25;eye.left_expression.wide=.5
            lip=LipWire();lip.frame=7;lip.time=12;lip.weights[0]=.625
            lip.weights[34]=.875;lip.weights[59]=.125
            legacy=LipWireV1();legacy.frame=8;legacy.weights[26]=.375
            publish(eye,directory=directory,eye_aux=bytes(224)+bytes([99])*20000)
            publish(lip,directory=directory,preview=bytes([77])*320000)
            publish(legacy,directory=directory)
            first=read_live_frame('eye',directory=directory);data=first.as_dict()
            self.assertEqual((data['frame_sequence'],data['timestamp']),(42,123))
            self.assertEqual((data['left']['validity'],data['left']['openness'],data['left']['direction'][0]),(31,.75,.25))
            self.assertEqual(data['left_expression']['wide'],.5)
            self.assertTrue(data['auxiliary_present']);self.assertNotIn('image',data)
            facial=read_live_frame('lip',directory=directory).as_dict()
            self.assertTrue(facial['auxiliary_present'])
            self.assertEqual(facial['weights'][0],.625)
            self.assertEqual(len(facial['expressions']),37)
            self.assertEqual(facial['expressions']['JawRight'],facial['weights'][0])
            self.assertEqual(facial['expressions']['TongueUpLeftMorph'],.875)
            self.assertEqual(facial['weights'][59],.125)
            self.assertNotIn('expressions',read_live_frame('lip-v1',directory=directory).as_dict())
            self.assertEqual(read_live_frame('lip-v1',directory=directory).as_dict()['weights'][26],.375)
            eye.verbose.left.openness=0
            self.assertEqual(first.data.verbose.left.openness,.75)

    def test_legacy_eye_reads_camera_and_legacy_prediction_from_one_publication(self):
        from sranipal_linux.frames import EyeData, Verbose
        with tempfile.TemporaryDirectory() as directory:
            modern = EyeDataV2()
            modern.frame_sequence, modern.timestamp = 48, 105
            modern.verbose.left.direction.x = .875
            modern.verbose.left.openness = .75
            camera = Verbose()
            camera.left.direction.x = .125
            camera.left.openness = .5
            legacy = bytes(camera) + struct.pack('<6f',1,2,.25,.625,4,5) + bytes(20000)
            for tail in (b'', bytes(120)):
                publish(modern, directory=directory, eye_aux=legacy+tail)
                sample = read_live_frame('eye-v1', directory=directory)
                self.assertIsInstance(sample.data, EyeData)
                self.assertIsNone(sample.auxiliary)
                fields = sample.as_dict()
                self.assertNotIn('left_expression', fields)
                self.assertEqual((fields['kind'], fields['no_user_raw'], fields['frame_sequence'], fields['timestamp']),
                                 ('eye-v1', 1, 48, 105))
                self.assertEqual((fields['left']['direction'][0], fields['left']['openness'], fields['right']['openness']),
                                 (.125, .25, .625))
                self.assertEqual(read_live_frame('eye-v1', directory=directory, include_auxiliary=True).auxiliary,
                                 legacy+tail)
            publish(modern, directory=directory)
            self.assertEqual(bytes(read_live_frame('eye-v1', directory=directory).data), bytes(modern)[:C.sizeof(EyeData)])
            publish(modern, directory=directory, eye_aux=bytes(camera)+struct.pack('<6f',0,0,0,0,0,float('nan'))+bytes(20000))
            with self.assertRaises(LiveFrameError):
                read_live_frame('eye-v1', directory=directory)

    def test_subscriber_skips_unchanged_image_bytes_but_reads_same_timestamp_replacement(self):
        from sranipal_linux import live_readout
        with tempfile.TemporaryDirectory() as directory:
            frame = LipWire()
            stamp = time.monotonic_ns()
            with patch('sranipal_linux.frames.time.monotonic_ns', return_value=stamp):
                publish(frame,directory,preview=bytes(320000))
                first = read_live_frame('lip',directory=directory,include_auxiliary=True)
                with patch.object(live_readout,'_read_exact',wraps=live_readout._read_exact) as reads:
                    self.assertIsNone(read_live_frame('lip',directory=directory,include_auxiliary=True,
                                                      skip_identity=first.identity))
                    self.assertEqual([c.args[1] for c in reads.call_args_list],[24])
                image = b'x'*320000
                publish(frame,directory,preview=image)
                next_frame = read_live_frame('lip',directory=directory,include_auxiliary=True,skip_identity=first.identity)
                self.assertEqual(next_frame.auxiliary,image)
                self.assertEqual(next_frame.published_monotonic_ns,first.published_monotonic_ns)

    def test_staleness_future_timestamp_and_corrupt_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(read_live_frame('eye',directory=directory))
            with patch('sranipal_linux.frames.time.monotonic_ns',return_value=1_000_000_000):publish(EyeDataV2(),directory=directory)
            self.assertIsNotNone(read_live_frame('eye',directory=directory,clock_ns=lambda:1_500_000_000))
            self.assertIsNone(read_live_frame('eye',directory=directory,clock_ns=lambda:1_500_000_001))
            self.assertIsNone(read_live_frame('eye',directory=directory,clock_ns=lambda:999_999_999))
            path=Path(directory)/'eye.frame';packet=bytearray(path.read_bytes())
            struct.pack_into('<f',packet,24+16+32,float('nan'));path.write_bytes(packet)
            with self.assertRaises(LiveFrameError):read_live_frame('eye',directory=directory,clock_ns=lambda:1_000_000_000)
            path.write_bytes(b'incomplete')
            with self.assertRaises(LiveFrameError):read_live_frame('eye',directory=directory)

    def test_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'eye.frame';path.symlink_to('/dev/null')
            with self.assertRaises(LiveFrameError):read_live_frame('eye',directory=directory)

    def test_cli_prints_json_and_reports_no_fresh_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            output=io.StringIO();error=io.StringIO()
            with redirect_stdout(output),redirect_stderr(error):
                self.assertEqual(main(['--kind','eye','--directory',directory]),2)
                frame=EyeDataV2();frame.frame_sequence=17;publish(frame,directory=directory)
                self.assertEqual(main(['--kind','eye','--directory',directory]),0)
            self.assertEqual(json.loads(output.getvalue())['frame_sequence'],17)
            self.assertIn('No fresh frame',error.getvalue())

    def test_follow_reports_frame_and_availability_transitions_once(self):
        with tempfile.TemporaryDirectory() as directory:
            publish(EyeDataV2(),directory=directory)
            frame=read_live_frame('eye',directory=directory)
            states=iter((None,frame,frame,None,frame));calls=[0]
            def sleep(_):
                calls[0]+=1
                if calls[0]==5:raise KeyboardInterrupt
            output=io.StringIO()
            with patch('sranipal_linux.live_readout.read_live_frame',side_effect=lambda *a,**k:next(states)),\
                 patch('sranipal_linux.live_readout.time.sleep',side_effect=sleep),redirect_stdout(output):
                self.assertEqual(main(['--kind','eye','--directory',directory,'--follow']),0)
            events=[json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual([event['available'] for event in events],[False,True,False,True])

    def test_live_readout_does_not_open_devices(self):
        with tempfile.TemporaryDirectory() as directory:
            frame=EyeDataV2();publish(frame,directory=directory)
            original=os.open;seen=[]
            def record(path,*args,**kwargs):seen.append(str(path));return original(path,*args,**kwargs)
            with patch('sranipal_linux.live_readout.os.open',side_effect=record):
                self.assertIsNotNone(read_live_frame('eye',directory=directory))
            self.assertEqual(seen,[str(Path(directory)/'eye.frame')])
