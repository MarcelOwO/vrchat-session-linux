import unittest
from sranipal_linux.lip_camera_exchange import camera_property_exchange,query_camera_packing,query_camera_packing_with_property_operation
from sranipal_linux.lip_property_call import property_header

class ExchangeTests(unittest.TestCase):
    def test_integrated_property_query_retries_and_decodes_response(self):
        calls=[];waits=[]
        def operation(header,buffer):
            calls.append((header,buffer))
            if len(calls)==1:return (1,buffer)
            if header==property_header('set',7):return (0,buffer)
            response=bytearray(len(buffer));response[0]=0x56;response[17]=1
            return 0,bytes(response)
        result=query_camera_packing_with_property_operation(64,7,operation,waits.append)
        self.assertTrue(result.source_mode);self.assertTrue(result.validated_mode)
        self.assertEqual([header for header,_ in calls],[property_header('set',7)]*2+[property_header('get',7)])
        self.assertEqual(waits,[.001])

    def test_integrated_failure_preserves_all_reference_retry_layers(self):
        calls=[];waits=[]
        def operation(header,buffer):
            calls.append(header)
            return 1,buffer
        result=query_camera_packing_with_property_operation(64,7,operation,waits.append)
        self.assertIsNone(result.validated_mode)
        self.assertEqual(calls.count(property_header('set',7)),144)
        self.assertEqual(calls.count(property_header('get',7)),1728)
        self.assertEqual(waits,[.001]*1870)

    def test_write_mutation_is_seen_by_subsequent_attempt(self):
        observed=[]
        def write(data):
            observed.append(data)
            return ((1,b'x'*len(data)) if len(observed)==1 else (0,data))
        response=b'V'+bytes(63)
        result=camera_property_exchange(bytes(64),write,lambda _:(0,response),lambda _:None)
        self.assertEqual(observed,[bytes(64),b'x'*64])
        self.assertEqual(result.buffer[-1:],b'x')
    def test_successful_query_and_mode(self):
        response=bytearray(64);response[0]=0x56;response[17]=7
        calls=[]
        result=query_camera_packing(64,lambda request:calls.append(request) or 0,
                                    lambda _: (0,bytes(response)),lambda _:self.fail('Unexpected wait'))
        self.assertTrue(result.source_mode);self.assertTrue(result.validated_mode)
        self.assertEqual((result.exchange.write_calls,result.exchange.read_calls),(1,1))
        self.assertEqual(calls[0][0],0x51)

    def test_failed_write_and_bad_marker_do_not_validate_response(self):
        response=bytearray(64);response[17]=1;waits=[]
        result=query_camera_packing(64,lambda _:1,lambda _: (0,bytes(response)),waits.append)
        self.assertTrue(result.source_mode);self.assertIsNone(result.validated_mode)
        self.assertEqual((result.exchange.write_calls,result.exchange.read_calls),(12,12))
        self.assertEqual(waits,[.001]*22)

    def test_failing_reads_preserve_source_retry_and_last_buffer(self):
        request=bytes(range(64));response=bytes(reversed(range(64)));waits=[]
        result=camera_property_exchange(request,lambda _:0,lambda _: (7,response),waits.append)
        self.assertEqual((result.status,result.read_calls),(7,144))
        self.assertEqual(result.buffer,response[1:]+request[-1:])
        self.assertEqual(len(waits),143)

    def test_invalid_helper_results_are_rejected(self):
        with self.assertRaises(ValueError):camera_property_exchange(bytes(64),lambda _:0,lambda _:(0,b''),lambda _:None)
        with self.assertRaises(ValueError):query_camera_packing(17,lambda _:0,lambda _:(0,b''),lambda _:None)
