import struct
import unittest
from types import SimpleNamespace
from sranipal_linux.calibration_profile_event import decode_calibration_profile_event
from sranipal_linux.eye_session import EyeSession,SessionState
from sranipal_linux.tobii_link import UsbServiceMessage
from sranipal_linux.tobii_protocol import ServiceMessage

class Link:
    def __init__(self,events):self.events=events;self.closed=False
    def poll(self,deadline):return SimpleNamespace(events=self.events,responses=(),expired_requests=())
    def close(self):self.closed=True

class ProfileEventTests(unittest.TestCase):
    def test_profile_updates_are_consumed_without_disturbing_stream_events(self):
        payload=struct.pack('>BII',2,4,42)
        profile=UsbServiceMessage(0,ServiceMessage(0x53,0,0,3220,0,payload))
        image=UsbServiceMessage(0,ServiceMessage(0x53,0,0,0x508,0,b''))
        link=Link((profile,image));session=EyeSession(link,response_profile='revision')
        session.state=SessionState.STREAMING;session.subscribed=[0x508]
        self.assertEqual(session.poll(1),(image,))
        self.assertEqual(session.device_calibration_profile_id,42)
        session.poll(2)
        self.assertEqual(session.calibration_profile_generation,1)
        def event(profile_id):
            data=struct.pack('>BII',2,4,profile_id)
            return UsbServiceMessage(0,ServiceMessage(0x53,0,0,3220,0,data))
        link.events=(event(43),event(42))
        session.poll(3)
        self.assertEqual(session.calibration_profile_generation,3)
        from sranipal_linux.calibration_restore import CalibrationRestorePlan
        self.assertFalse(CalibrationRestorePlan.from_session(session,42).needs_restore)
        session.close();self.assertIsNone(session.device_calibration_profile_id)
        with self.assertRaises(ValueError):CalibrationRestorePlan.from_session(session,42)

    def test_malformed_profile_event_fails_session(self):
        profile=UsbServiceMessage(0,ServiceMessage(0x53,0,0,3220,0,b'bad'))
        link=Link((profile,));session=EyeSession(link,response_profile='revision')
        session.state=SessionState.STREAMING
        with self.assertRaises(ValueError):session.poll(1)
        self.assertEqual(session.state,SessionState.FAILED);self.assertTrue(link.closed)
        for raw in (b'',struct.pack('>BII',1,4,42),struct.pack('>BII',2,5,42)):
            with self.assertRaises(ValueError):decode_calibration_profile_event(raw)
