import unittest
from sranipal_linux.runtime_connection import RuntimeConnection,context_info_from_pointer


class Backend:
    def __init__(self):self.exists=False;self.error=0;self.calls=[]
    def get_context_info(self,kind):
        self.calls.append(('query',kind));return 0 if self.exists else -1
    def create_context(self,name,option):
        self.calls.append(('create',name,option))
        if self.error==0:self.exists=True
        return self.error


class RuntimeConnectionTests(unittest.TestCase):
    def test_context_creation_reuse_loss_and_failure_are_distinct(self):
        backend=Backend();client=RuntimeConnection(backend)
        backend.error=1001
        self.assertEqual(client.connect(),1001);self.assertFalse(client.created)
        backend.error=0
        self.assertEqual(client.connect(),0);self.assertTrue(client.created)
        self.assertEqual(client.connect(),0)
        self.assertEqual(backend.calls,[('query',0),('create','',0),('query',0),('create','',0),('query',0)])
        backend.exists=False;backend.error=-2
        self.assertEqual(client.connect(),-2);self.assertTrue(client.created)
        self.assertEqual(backend.calls[-2:],[('query',0),('create','',0)])
        backend.error=0;self.assertEqual(client.connect(),0)

    def test_existing_backend_context_still_requires_sdk_creation(self):
        backend=Backend();backend.exists=True;client=RuntimeConnection(backend)
        self.assertEqual(client.connect(),0)
        self.assertEqual(backend.calls,[('query',0),('create','',0)])

    def test_original_context_presence_result_and_signed_error(self):
        self.assertEqual(context_info_from_pointer(0),-1)
        for pointer in (1,0x8000000000000000,0xffffffffffffffff):
            self.assertEqual(context_info_from_pointer(pointer),0)
        backend=Backend();backend.error=0xffffffff
        self.assertEqual(RuntimeConnection(backend).connect(),-1)
        for pointer in (-1,True,1<<64,1.0):
            with self.assertRaises(ValueError):context_info_from_pointer(pointer)


class RegistrationTests(unittest.TestCase):
    def test_register_through_context_and_ignore_unrelated_callback(self):
        import struct
        from sranipal_linux.runtime_connection import RegistrationBackend
        from sranipal_linux.runtime_protocol import RuntimeRequestIds, context_registration

        class Channel:
            requests = []
            replies = iter([b'\x01\x00', struct.pack('<Hi', 65535, -2),
                           struct.pack('<Hi', 0, 0) + b'extra'])
            def send_request(self, packet): self.requests.append(packet)
            def receive_callback(self, deadline): return next(self.replies)

        backend = RegistrationBackend(Channel(), 55, 'linux')
        backend.ids = RuntimeRequestIds(65534)
        connection = RuntimeConnection(backend)
        self.assertEqual([connection.connect() for _ in range(3)], [-2, 0, 0])
        self.assertEqual(Channel.requests, [context_registration(55, i, 'linux') for i in (65535, 0)])

    def test_truncated_matching_status_invalidates_channel(self):
        from sranipal_linux.runtime_connection import RegistrationBackend
        class Channel:
            def send_request(self, packet): pass
            def receive_callback(self, deadline): return b'\x01\x00\x00'
        backend = RegistrationBackend(Channel(), 42, 'linux')
        connection = RuntimeConnection(backend)
        with self.assertRaises(ValueError): connection.connect()
        self.assertEqual(backend.get_context_info(0), -1)
        with self.assertRaises(ConnectionError): connection.connect()

    def test_late_success_cannot_complete_registration(self):
        from unittest.mock import patch
        from sranipal_linux.runtime_connection import RegistrationBackend
        class Channel:
            def send_request(self, packet): pass
            def receive_callback(self, deadline): return bytes.fromhex('010000000000')
        backend = RegistrationBackend(Channel(), 42, 'linux', timeout=1)
        connection = RuntimeConnection(backend)
        with patch('time.monotonic', side_effect=[10, 10, 11]), self.assertRaises(TimeoutError):
            connection.connect()
        self.assertFalse(connection.created)
        self.assertEqual(backend.get_context_info(0), -1)

    def test_destroy_preserves_error_and_cannot_replay(self):
        import struct
        from sranipal_linux.runtime_connection import RegistrationBackend

        class Channel:
            sent = []
            def send_request(self, packet):
                self.sent.append(packet)
            def receive_callback(self, deadline):
                return struct.pack('<Hi', 1, -7)

        backend = RegistrationBackend(Channel(), 42, 'linux')
        self.assertEqual(backend.destroy_context(), -7)
        self.assertEqual(backend.get_context_info(0), -1)
        self.assertEqual(backend.destroy_context(), 0)
        self.assertEqual(Channel.sent, [struct.pack('<I5H', 42, 1, 2, 0, 0, 0)])
