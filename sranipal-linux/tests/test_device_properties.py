import struct
import unittest
from types import SimpleNamespace
from sranipal_linux.eye_session import EyeSession,EyeSessionError,SessionState
from sranipal_linux.device_properties import decode_device_property
from sranipal_linux.tobii_protocol import ServiceMessage,ServiceProtocolError
from test_eye_session import Link

class QueryLink(Link):
    def poll(self,deadline):return self.batch

class PropertyTests(unittest.TestCase):
    def test_paired_frequency_notification_rejects_invalid_structure(self):
        from sranipal_linux.device_properties import decode_output_frequency_notification
        pair=struct.pack('>BIIBIIBII',5,4,0x22af8,2,4,1,2,4,60)
        for payload in (pair[:-1],pair+b'x',pair[:8]+b'x'+pair[9:],
                        pair[:9]+b'\x01'+pair[10:],pair[:18]+b'\x03'+pair[19:]):
            with self.subTest(payload=payload),self.assertRaises(ValueError):
                decode_output_frequency_notification(payload,opcode=1680)

    def test_frequency_enumeration_limits_output_like_original_and_routes_reply(self):
        link=QueryLink();session=EyeSession(link,response_profile='platform-service');session.state=SessionState.STREAMING
        for count in (0,2,10,15):
            command=session.query_device_property('output_frequencies');self.assertEqual(command.opcode,1630)
            values=tuple(30.*(i+1) for i in range(count))
            payload=b'\x18'+struct.pack('>II',4+count*4,count)+b''.join(struct.pack('>i',int(v*65536)) for v in values)
            link.batch=SimpleNamespace(responses=((None,link.reply(payload)),),expired_requests=(),events=())
            session.poll(1);self.assertEqual(session.device_properties['output_frequencies'],values[:10])
        session.close()

    def test_frequency_enumeration_rejects_inconsistent_lengths(self):
        for payload in (b'\x18'+struct.pack('>II',4,1),b'\x18'+struct.pack('>II',8,0),
                        b'\x17'+struct.pack('>II',4,0),b'\x18'+struct.pack('>II',4,0)+b'x'):
            with self.assertRaises(ServiceProtocolError):decode_device_property(ServiceMessage(0x52,1,0,1630,0,payload))
    def test_enabled_eye_update_uses_tracker_enum_and_requires_readback(self):
        link=QueryLink();session=EyeSession(link,response_profile='platform-service');session.state=SessionState.STREAMING
        for value in (1,2,3):
            session.device_properties['enabled_eye']=99
            command=session.set_enabled_eye(value)
            self.assertEqual(command.opcode,3160)
            self.assertEqual(command.payload,b'\x02'+struct.pack('>II',4,value))
            self.assertNotIn('enabled_eye',session.device_properties)
            with self.assertRaises(EyeSessionError):session.set_output_frequency(120.)
            link.batch=SimpleNamespace(responses=((None,link.reply()),),expired_requests=(),events=())
            session.poll(1)
            self.assertEqual(session.device_property_updates['enabled_eye'],{'requested':value,'outcome':'acknowledged','device_status':0})
            self.assertNotIn('enabled_eye',session.device_properties)
        session.query_device_property('enabled_eye')
        link.batch=SimpleNamespace(responses=((None,link.reply(b'\x02'+struct.pack('>II',4,2))),),expired_requests=(),events=())
        session.poll(1);self.assertEqual(session.device_properties['enabled_eye'],2)
        session.close()

    def test_enabled_eye_update_uncertainty_and_invalid_values(self):
        link=QueryLink();session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        for value in (0,4,True,1.,'1'):
            with self.assertRaises(ValueError):session.set_enabled_eye(value)
        self.assertEqual(link.commands,[])
        command=session.set_enabled_eye(3)
        link.batch=SimpleNamespace(responses=(),expired_requests=(command,),events=())
        session.poll(1)
        self.assertEqual(session.device_property_updates['enabled_eye']['outcome'],'uncertain')
        self.assertEqual(len(link.commands),1)
        session.set_enabled_eye(2)
        link.batch=SimpleNamespace(responses=((None,link.reply(b'unexpected')),),expired_requests=(),events=())
        session.poll(1);self.assertEqual(session.device_property_updates['enabled_eye']['outcome'],'uncertain')
        session.set_enabled_eye(1);session.close()
        self.assertEqual(session.device_property_updates['enabled_eye']['outcome'],'uncertain')
    def test_frequency_update_acknowledgment_is_separate_from_readback(self):
        link=QueryLink();session=EyeSession(link,response_profile='platform-service');session.state=SessionState.STREAMING
        session.device_properties['output_frequency']=90.
        command=session.set_output_frequency(120.)
        self.assertEqual(command.opcode,1620)
        self.assertEqual(command.payload,b'\x03'+struct.pack('>Ii',4,120*65536))
        self.assertNotIn('output_frequency',session.device_properties)
        with self.assertRaises(EyeSessionError):session.set_output_frequency(100.)
        link.batch=SimpleNamespace(responses=((None,link.reply()),),expired_requests=(),events=())
        session.poll(1)
        self.assertEqual(session.device_property_updates['output_frequency']['outcome'],'acknowledged')
        self.assertNotIn('output_frequency',session.device_properties)
        session.query_device_property('output_frequency')
        link.batch=SimpleNamespace(responses=((None,link.reply(b'\x03'+struct.pack('>Ii',4,119*65536))),),expired_requests=(),events=())
        session.poll(1);self.assertEqual(session.device_properties['output_frequency'],119.)
        session.close()

    def test_frequency_update_timeout_rejection_and_disconnect(self):
        link=QueryLink();session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        command=session.set_output_frequency(120.)
        link.batch=SimpleNamespace(responses=(),expired_requests=(command,),events=())
        session.poll(1);self.assertEqual(session.device_property_updates['output_frequency']['outcome'],'uncertain')
        self.assertEqual(len(link.commands),1)
        session.set_output_frequency(90.)
        link.batch=SimpleNamespace(responses=((None,link.reply(status=7)),),expired_requests=(),events=())
        session.poll(1);self.assertEqual(session.device_property_updates['output_frequency']['outcome'],'rejected')
        session.set_output_frequency(80.);session.close()
        self.assertEqual(session.device_property_updates['output_frequency']['outcome'],'uncertain')

    def test_invalid_frequency_never_reaches_transport(self):
        link=QueryLink();session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        for value in (0,-1,True,float('inf'),float('nan'),32768,1e-10):
            with self.subTest(value=value),self.assertRaises(ValueError):session.set_output_frequency(value)
        self.assertEqual(link.commands,[])
        session.close()
    def test_session_queries_and_control_ownership(self):
        link=QueryLink();session=EyeSession(link,response_profile='platform-service');session.state=SessionState.STREAMING
        self.assertEqual(link.commands,[])
        for name,opcode,payload,value in (('output_frequency',1610,b'\x03'+struct.pack('>Ii',4,120*65536),120.),
                                         ('enabled_eye',3170,b'\x02'+struct.pack('>II',4,0),3)):
            command=session.query_device_property(name);self.assertEqual(command.opcode,opcode)
            with self.assertRaises(EyeSessionError):session.query_device_property(name)
            with self.assertRaises(EyeSessionError):session.query_tracker_state()
            with self.assertRaises(EyeSessionError):session.calibrate('start')
            with self.assertRaises(EyeSessionError):session.stop()
            link.batch=SimpleNamespace(responses=((None,link.reply(payload)),),expired_requests=(),events=())
            self.assertEqual(session.poll(1),())
            self.assertEqual(session.device_properties[name],value)
            self.assertIsNone(session.device_property_pending)
        session.close();self.assertEqual(session.device_properties,{})

    def test_timeout_and_rejected_response_keep_tracking_active(self):
        link=QueryLink();session=EyeSession(link,response_profile='revision');session.state=SessionState.STREAMING
        command=session.query_device_property('enabled_eye')
        link.batch=SimpleNamespace(responses=(),expired_requests=(command,),events=())
        session.poll(1);self.assertIn('timed out',session.device_property_errors['enabled_eye'])
        session.query_device_property('enabled_eye')
        self.assertNotIn('enabled_eye',session.device_property_errors)
        link.batch=SimpleNamespace(responses=((None,link.reply(b'bad')),),expired_requests=(),events=())
        session.poll(1);self.assertIn('enabled_eye',session.device_property_errors)
        self.assertNotIn('enabled_eye',session.device_properties)
        self.assertEqual(session.state,SessionState.STREAMING)
        session.close()

    def test_decoder_rejects_wrong_status_shape_and_tag(self):
        for message in (ServiceMessage(0x53,0,0,1610,0,bytes(9)),
                        ServiceMessage(0x52,1,0,1610,7,bytes(9)),
                        ServiceMessage(0x52,1,0,1610,0,b'\x01'+struct.pack('>II',4,1)),
                        ServiceMessage(0x52,1,0,3170,0,b'')):
            with self.assertRaises(ServiceProtocolError):decode_device_property(message)
