import struct
import unittest
from sranipal_linux.tobii_protocol import ServiceFramer,RequestBroker,ServiceProtocolError,decode_service_message
from sranipal_linux.tobii_commands import calibration_start,calibration_stop,tracker_state_query

def response(identity=1,opcode=1010,status=0,body=b''):
    payload=b'\0\0'+body if body else b''
    return struct.pack('>6I',0x52,identity,0,opcode,status,len(payload))+payload

class ServiceProtocolTests(unittest.TestCase):
    def test_tracker_state_query_request_and_correlation(self):
        broker=RequestBroker()
        command=broker.request(tracker_state_query)
        self.assertEqual(command.encode(),struct.pack('>6I',0x51,1,0,1490,0,0))
        with self.assertRaises(ServiceProtocolError):
            broker.accept(decode_service_message(response(1,1491)))
        _,reply=broker.accept(decode_service_message(response(1,1490)))
        self.assertEqual(reply.opcode,1490)

    def test_fragmentation_coalescing_status_and_calibration_routing(self):
        stream=response(status=9)+response(2,1100,body=b'\x15'+struct.pack('>II',7,3)+b'abc')
        for width in (1,7,23,24,25,256):
            framer=ServiceFramer();messages=[]
            for offset in range(0,len(stream),width):messages+=framer.feed(stream[offset:offset+width])
            framer.finish()
            self.assertEqual(messages[0].status,9)
            self.assertEqual(messages[1].calibration_reply().payload[-3:],b'abc')

    def test_invalid_prefix_oversize_and_truncated_stream(self):
        framer=ServiceFramer()
        with self.assertRaises(ServiceProtocolError):framer.feed(struct.pack('>6I',0x52,1,0,1,0,2**32-1))
        self.assertEqual(len(framer.feed(response())),1)
        with self.assertRaises(ServiceProtocolError):framer.feed(struct.pack('>6I',0x52,1,0,1,0,2)+b'\0\1')
        framer.feed(response()[:-1])
        with self.assertRaises(ServiceProtocolError):framer.finish()

    def test_requests_are_correlated_out_of_order_without_accepting_events(self):
        broker=RequestBroker()
        first=broker.request(calibration_start);second=broker.request(calibration_stop)
        with self.assertRaises(ServiceProtocolError):broker.accept(decode_service_message(response(first.message_id,1020)))
        pending,message=broker.accept(decode_service_message(response(second.message_id,second.opcode,status=4)))
        self.assertEqual(message.status,4)
        self.assertEqual(pending.opcode,1020)
        broker.accept(decode_service_message(response(first.message_id,first.opcode)))
        with self.assertRaises(ServiceProtocolError):broker.accept(message)

    def test_timeout_cancellation_disconnect_and_backpressure(self):
        now=[0]
        broker=RequestBroker(clock=lambda:now[0],timeout=5,max_pending=1)
        first=broker.request(calibration_start)
        with self.assertRaises(RuntimeError):broker.request(calibration_start)
        now[0]=5
        self.assertEqual(broker.expire()[0].message_id,first.message_id)
        second=broker.request(calibration_start)
        broker.cancel(second.message_id)
        third=broker.request(calibration_start)
        self.assertEqual(broker.disconnect()[0].message_id,third.message_id)
        fourth=broker.request(calibration_start)
        self.assertGreater(fourth.message_id,third.message_id)
        for command in (first,second,third):
            with self.assertRaises(ServiceProtocolError):broker.accept(decode_service_message(response(command.message_id)))
        now[0]=10
        with self.assertRaises(TimeoutError):broker.accept(decode_service_message(response(fourth.message_id)))
