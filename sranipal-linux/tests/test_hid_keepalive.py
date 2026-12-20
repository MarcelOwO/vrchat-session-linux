import queue
import errno
import threading
import time
import unittest
from sranipal_linux.eye_hid import build_keepalive,build_status_request
from sranipal_linux.hid_keepalive import HidKeepaliveWorker,HidKeepaliveDisconnected,KeepaliveState
from sranipal_linux.hid_control import HidDisconnected

class Transport:
    def __init__(self):self.reports=queue.Queue();self.sent=[];self.fail=False;self.sent_event=threading.Event()
    def read(self,deadline):
        try:return self.reports.get(timeout=.02)
        except queue.Empty:return None
    def send_feature(self,report):
        if self.fail:raise OSError('synthetic failure')
        self.sent.append(report);self.sent_event.set()

class KeepaliveTests(unittest.TestCase):
    def wait_count(self,worker,count):
        deadline=time.monotonic()+1
        while worker.keepalives_sent<count and time.monotonic()<deadline:time.sleep(.001)
        self.assertEqual(worker.keepalives_sent,count)
    def test_explicit_start_valid_report_response_and_stop(self):
        now=[0.];transport=Transport();worker=HidKeepaliveWorker(transport,b'12345',request_status=True,clock=lambda:now[0])
        self.assertEqual(transport.sent,[]);worker.start();worker.wait_ready(1)
        self.assertEqual(transport.sent,[build_status_request()])
        report=b'\x03\xd0\x2c'+bytes(59)+b'\x12\x34'
        transport.sent_event.clear();transport.reports.put(report)
        self.assertTrue(transport.sent_event.wait(1));self.wait_count(worker,1);self.assertEqual(transport.sent[-1],build_keepalive(b'12345',report))
        transport.reports.put(report);time.sleep(.05);self.assertEqual(worker.keepalives_sent,1)
        now[0]=.6;transport.sent_event.clear();transport.reports.put(report)
        self.assertTrue(transport.sent_event.wait(1));self.wait_count(worker,2)
        worker.stop();self.assertEqual(worker.state,KeepaliveState.STOPPED)
        self.assertEqual(worker.status_snapshot(), {'valid_status_reports': 3, 'ignored_reports': 0,
                         'status_requests_sent': 1, 'keepalive_responses_sent': 2, 'status_codes': {'0': 3}})
    def test_send_failure_stops_and_propagates_without_retry(self):
        transport=Transport();transport.fail=True
        worker=HidKeepaliveWorker(transport,b'12345',request_status=True);worker.start()
        with self.assertRaises(RuntimeError):worker.wait_ready(1)
        worker.stop();self.assertEqual(worker.state,KeepaliveState.FAILED)
    def test_owned_handle_closes_after_blocked_feature_returns(self):
        from unittest.mock import Mock
        entered, release, closed = (threading.Event() for _ in range(3))
        def send(report):
            entered.set()
            release.wait(2)
            self.assertFalse(closed.is_set())
        transport = Mock()
        transport.send_feature.side_effect = send
        transport.close.side_effect = closed.set
        worker = HidKeepaliveWorker(transport, b'12345', request_status=True, own_transport=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            with self.assertRaisesRegex(TimeoutError,'still in use'):
                worker.stop(timeout=.01)
            transport.close.assert_not_called()
        finally:
            release.set()
            self.assertTrue(closed.wait(1))
            worker.stop()
        self.assertEqual(worker.state, KeepaliveState.STOPPED)
        transport.read.assert_not_called()
        transport.close.assert_called_once_with()

    def test_start_failure_cleanly_releases_owned_but_not_borrowed_transport(self):
        from unittest.mock import Mock, patch
        for owned in (True,False):
            with self.subTest(owned=owned):
                transport = Mock()
                worker = HidKeepaliveWorker(transport,b'12345',own_transport=owned)
                with patch.object(threading.Thread,'start',side_effect=RuntimeError('cannot start')):
                    with self.assertRaisesRegex(RuntimeError,'cannot start'):
                        worker.start()
                worker.stop()
                worker.stop()
                self.assertEqual(transport.close.call_count,int(owned))
                transport.send_feature.assert_not_called()

    def test_invalid_serial_does_not_start(self):
        transport=Transport()
        with self.assertRaises(ValueError):HidKeepaliveWorker(transport,b'')
        self.assertEqual(transport.sent,[])

    def test_hid_read_disconnect_is_distinguished_from_feature_failure(self):
        class Disconnected(Transport):
            def read(self,deadline):raise HidDisconnected(errno.ENODEV,'gone')
        worker=HidKeepaliveWorker(Disconnected(),b'12345');worker.start()
        worker._thread.join(1)
        with self.assertRaises(HidKeepaliveDisconnected):worker.check()
        worker.stop()
        transport=Transport();transport.fail=True
        worker=HidKeepaliveWorker(transport,b'12345',request_status=True);worker.start()
        worker._thread.join(1)
        with self.assertRaises(RuntimeError) as error:worker.check()
        self.assertNotIsInstance(error.exception,HidKeepaliveDisconnected)
        worker.stop()
