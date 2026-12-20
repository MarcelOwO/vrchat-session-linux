"""Native ABI validation and Python ownership forwarding without physical I/O.

Scheduling itself is tested with native threads and a fake Rust transport.
"""
import ctypes as C
import errno
import gc
import os
import struct
import threading
import unittest
from unittest.mock import patch
from sranipal_linux.hid_control import HidDisconnected
from sranipal_linux.hid_keepalive import HidKeepaliveWorker, HidKeepaliveDisconnected, KeepaliveState
from sranipal_linux.keepalive_backend import keepalive_backend
from sranipal_linux.rust_hid_io import RustLinuxHid
from sranipal_linux.rust_hid_keepalive import RustHidKeepaliveWorker, library, SNAPSHOT_BYTES
from sranipal_linux.rust_usb_io import Response
from test_rust_hid import FakeLibrary

class Function:
    def __init__(self, function): self.function = function
    def __call__(self, *args): return self.function(*args)

class Boundary(FakeLibrary):
    def __init__(self):
        super().__init__()
        self.created=[]; self.actions=[]; self.retired=[]; self.create_error=0
        self.state=0; self.kind=0; self.number=0; self.failures={}; self.wait=None
        self.srl_hid_worker_abi_version=Function(lambda:1)
        self.srl_hid_worker_create=Function(self.create)
        self.srl_hid_worker_call=Function(self.call)
        self.srl_hid_worker_close=Function(lambda handle:self.retired.append(handle) or 0)
    def create(self, handle, serial, length, request, own, response):
        self.created.append((handle,C.string_at(serial,length),request,own))
        C.cast(response,C.POINTER(Response))[0]=Response(value=321)
        return self.create_error
    def call(self, handle, action, timeout, output, capacity, response):
        self.actions.append((handle,action,timeout))
        if action == 2 and self.wait: self.wait()
        status,number=self.failures.get(action,(0,0));answer=Response(errno=number)
        if not status:
            if action == 0:
                codes=[0]*256;codes[1]=17;codes[255]=3
                raw=struct.pack('<8I260Q',self.state,1,0,1,0,0,self.kind,self.number,20,2,1,4,*codes)
                assert capacity == len(raw);C.memmove(output,raw,len(raw));answer.written=len(raw)
            elif action == 1: self.state=1
            elif action == 4: self.state=3
        C.cast(response,C.POINTER(Response))[0]=answer
        return status

class NativeKeepaliveTests(unittest.TestCase):
    def make(self, *, own=False):
        fake=Boundary()
        with patch('sranipal_linux.rust_hid_io.library',return_value=fake):
            device=RustLinuxHid('/dev/hidraw7',writable=True)
        self.addCleanup(device.close)
        worker=HidKeepaliveWorker(device,b'unit-A',request_status=True,own_transport=own,backend='rust')
        self.addCleanup(worker._finalizer)
        return fake,device,worker

    def test_factory_pins_library_owns_transport_and_forwards_lifecycle(self):
        fake,device,worker=self.make(own=True)
        self.assertIsInstance(worker,RustHidKeepaliveWorker)
        self.assertEqual(fake.created,[(123,b'unit-A',1,1)])
        self.assertEqual(fake.calls,[]);self.assertEqual(fake.actions,[])
        self.assertFalse(device._finalizer.alive)
        with patch('sranipal_linux.rust_hid_keepalive.hid_library',side_effect=AssertionError('changed library')):
            self.assertEqual(worker.state,KeepaliveState.NEW)
            self.assertIs(worker.start(),worker);worker.wait_ready(.25);worker.check()
            self.assertEqual(worker.state,KeepaliveState.RUNNING)
            worker.stop(.5);worker.stop(0)
            self.assertEqual(worker.state,KeepaliveState.STOPPED)
        device.close();self.assertEqual(fake.closed,[])
        with self.assertRaisesRegex(RuntimeError,'closed'):device.read(0)
        worker._finalizer();worker._finalizer();self.assertEqual(fake.retired,[321])

    def test_borrowed_transport_keeps_owner_and_status_dictionary(self):
        fake,device,worker=self.make()
        self.assertTrue(device._finalizer.alive)
        self.assertEqual(worker.status_snapshot(),{'valid_status_reports':20,'ignored_reports':2,
                         'status_requests_sent':1,'keepalive_responses_sent':4,'status_codes':{'1':17,'255':3}})
        self.assertEqual((worker.valid_reports,worker.ignored_reports,worker.status_requests_sent,worker.keepalives_sent),(20,2,1,4))
        self.assertIsNone(worker.last_error)
        fake.kind=17;fake.number=errno.ENODEV
        self.assertIsInstance(worker.last_error,HidDisconnected)
        worker.stop();self.assertEqual(fake.closed,[])
        worker._finalizer();device.close();self.assertEqual(fake.closed,[123])

    def test_invalid_construction_never_consumes_transport(self):
        fake,device,worker=self.make()
        before=list(fake.created)
        for options in ({'serial':b''},{'serial':bytearray(b'a')},{'serial':b'a\0'},{'serial':b'a'*1025},
                        {'request_status':1},{'own_transport':1},{'clock':lambda:1}):
            kwargs={'serial':b'unit-A',**options}
            with self.assertRaises(ValueError):HidKeepaliveWorker(device,backend='rust',**kwargs)
        with self.assertRaises(TypeError):HidKeepaliveWorker(object(),b'a',backend='rust')
        self.assertTrue(device._finalizer.alive);self.assertEqual(fake.created,before)
        fake.create_error=5
        with self.assertRaisesRegex(RuntimeError,'closed'):
            HidKeepaliveWorker(device,b'a',backend='rust',own_transport=True)
        self.assertTrue(device._finalizer.alive)
        fake.srl_hid_worker_abi_version=Function(lambda:2)
        with self.assertRaisesRegex(RuntimeError,'ABI'):HidKeepaliveWorker(device,b'a',backend='rust')
        self.assertTrue(device._finalizer.alive)

    def test_errors_preserve_disconnect_and_uncertain_write_classification(self):
        fake,device,worker=self.make(own=True)
        for action,method in [(2,lambda:worker.wait_ready(.1)),(3,worker.check)]:
            for kind,error_type,cause_type in [(17,HidKeepaliveDisconnected,HidDisconnected),
                        (12,RuntimeError,OSError),(21,RuntimeError,RuntimeError)]:
                fake.failures[action]=(kind,errno.ENODEV)
                with self.assertRaises(error_type) as caught:method()
                self.assertIsInstance(caught.exception.__cause__,cause_type)
                if kind==12:self.assertNotIsInstance(caught.exception,HidKeepaliveDisconnected)
        fake.failures[4]=(20,0)
        with self.assertRaisesRegex(TimeoutError,'still in use'):worker.stop(0)
        self.assertTrue(worker._finalizer.alive);self.assertFalse(fake.closed);self.assertFalse(fake.retired)
        fake.failures.clear();worker.stop()
        for value in (-1,float('nan'),float('inf'),86401,True,'1'):
            with self.assertRaises(ValueError):worker.stop(value)

    def test_stop_can_run_while_another_python_caller_waits_for_ready(self):
        fake,device,worker=self.make(own=True);entered=threading.Event();release=threading.Event();errors=[]
        def wait():
            entered.set()
            if not release.wait(2):raise AssertionError('wait_ready held caller lock')
        fake.wait=wait
        def run():
            try:worker.wait_ready(1)
            except BaseException as e:errors.append(e)
        thread=threading.Thread(target=run);thread.start()
        try:
            self.assertTrue(entered.wait(1));worker.stop(0)
            self.assertIn((321,4,0),fake.actions)
        finally:release.set();thread.join(1)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[])

    def test_unreferenced_worker_retires_once_without_closing_owned_hid(self):
        fake=Boundary()
        with patch('sranipal_linux.rust_hid_io.library',return_value=fake):device=RustLinuxHid('/dev/hidraw7',writable=True)
        worker=HidKeepaliveWorker(device,b'unit-A',backend='rust',own_transport=True)
        worker.start();del worker;gc.collect()
        self.assertEqual(fake.retired,[321]);self.assertEqual(fake.closed,[]);device.close()

    def test_selection_is_independent_and_cli_rejects_before_open(self):
        with patch.dict(os.environ,SRANIPAL_LINUX_KEEPALIVE='python',SRANIPAL_LINUX_HID='rust'):
            self.assertEqual(keepalive_backend(),'python')
            worker=HidKeepaliveWorker(object(),b'unit-A')
            self.assertEqual(worker.backend,'python')
        with self.assertRaises(ValueError):keepalive_backend('auto')
        from sranipal_linux.eye_service_cli import parser,run
        args=parser().parse_args(['--device','/dev/bus/usb/001/002','--channel','0','--info-method','read',
            '--response-profile','platform-service','--clock-method','ctrl1','--sync-interval','5',
            '--duration','1','--association','wearable-only','--hid-node','/dev/hidraw7'])
        with patch.dict(os.environ,SRANIPAL_LINUX_HID='python',SRANIPAL_LINUX_KEEPALIVE='rust'),patch(
                'sranipal_linux.hid_control.LinuxHid') as opened:
            with self.assertRaisesRegex(ValueError,'requires SRANIPAL_LINUX_HID'):
                run(args,transport_factory=lambda *a,**k:self.fail('opened eye transport'))
            opened.assert_not_called()
        with patch.dict(os.environ,SRANIPAL_LINUX_HID='rust',SRANIPAL_LINUX_KEEPALIVE='rust'),patch(
                'sranipal_linux.rust_hid_keepalive.library',side_effect=RuntimeError('missing worker symbols')),patch(
                'sranipal_linux.hid_control.LinuxHid') as opened:
            with self.assertRaisesRegex(RuntimeError,'missing worker symbols'):
                run(args,transport_factory=lambda *a,**k:self.fail('opened eye transport'))
            opened.assert_not_called()

    def test_native_abi_rejects_invalid_handles_bounds_and_timeouts_without_io(self):
        lib=library();output=C.create_string_buffer(b'X'*SNAPSHOT_BYTES,SNAPSHOT_BYTES)
        response=Response(7,8,9,10);saved=bytes(response)
        for serial,request,own in [(b'',0,0),(b'a\0',0,1),(b'a'*1025,0,1),(b'a',2,1),(b'a',0,2)]:
            self.assertEqual(lib.srl_hid_worker_create(0,serial,len(serial),request,own,C.byref(response)),1)
        self.assertEqual(lib.srl_hid_worker_create(0,b'unit-A',6,1,1,C.byref(response)),5)
        for action,timeout,capacity,expected in [(0,0,SNAPSHOT_BYTES-1,1),(0,0,SNAPSHOT_BYTES,5),
                (1,1,0,1),(2,-1,0,1),(2,float('nan'),0,1),(2,float('inf'),0,1),(4,86401,0,1),(5,0,0,1),(4,0,0,5)]:
            self.assertEqual(lib.srl_hid_worker_call(0,action,timeout,output,capacity,C.byref(response)),expected)
        self.assertEqual(lib.srl_hid_worker_call(0,0,0,output,SNAPSHOT_BYTES,C.cast(output,C.POINTER(Response))),1)
        self.assertEqual(bytes(response),saved);self.assertEqual(output.raw,b'X'*SNAPSHOT_BYTES)
        self.assertEqual(lib.srl_hid_worker_close(0),0)

if __name__ == '__main__': unittest.main()
