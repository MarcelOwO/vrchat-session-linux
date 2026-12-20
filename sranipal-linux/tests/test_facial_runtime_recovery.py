"""Retained consumers across simulated facial capture replacement; no hardware."""
from contextlib import ExitStack
import ctypes as C
import io
import os
from pathlib import Path
import select
import socket
import struct
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sranipal_linux.frame_lease import FrameLease
from sranipal_linux.frames import LipDataV1,LipDataV2,LipWire,LipWireV1
from sranipal_linux.lip_runtime import FacialRuntimeState
from sranipal_linux.runtime_host import RuntimeHost,_read_output_frame
from sranipal_linux.runtime_protocol import ModuleCommand,RuntimeRequestHeader
from sranipal_linux.runtime_tcp import open_registration


class FacialCallbackGenerationTests(unittest.TestCase):
    def test_camera_duplicate_suppression_resets_between_producers(self):
        from sranipal_linux.runtime_host import _serve_subscriber
        generation=[0]
        reads=[]
        packets=[]
        image=bytes(320000)
        frames=[SimpleNamespace(kind=kind,data=SimpleNamespace(frame=1,time=8),
                                auxiliary=image,published_monotonic_ns=index+1)
                for index,kind in enumerate(('lip','lip-v1'))]

        class Peer:
            def settimeout(self,timeout):pass
            def makefile(self,mode):return io.BytesIO(bytes.fromhex('0053500000210000'))
            def sendall(self,payload):
                packets.append(payload)
                if len(packets)==2:generation[0]+=1  # Handshake, then the last old frame.

        class Poller:
            def register(self,*args):pass
            def poll(self,timeout):return [1] if len(reads)==len(frames) else []

        def read(kind,needs_aux,versions,seen):
            if reads:
                self.assertEqual(seen,{})
            frame=frames[len(reads)]
            seen[frame.kind]=frame.published_monotonic_ns
            reads.append(frame)
            return frame

        with patch('sranipal_linux.runtime_host.select.poll',return_value=Poller()),patch(
                'sranipal_linux.runtime_host._read_output_frame',side_effect=read):
            _serve_subscriber(Peer(),9,lambda kind:True,('lip','lip-v1'),
                              generation=lambda kind:generation[0])
        self.assertEqual(len(packets),3)  # Both captures, despite matching metadata and pixels.
        self.assertEqual(packets[1],packets[2])


class FacialRecoveryFixture(unittest.TestCase):
    callback_backend = None

    def setUp(self):
        self.resources=ExitStack()
        self.addCleanup(self.resources.close)
        self.directory=self.resources.enter_context(tempfile.TemporaryDirectory())
        self.resources.enter_context(patch.dict(os.environ,SRANIPAL_LINUX_FRAME_DIR=self.directory))
        self.old=SimpleNamespace(state=FacialRuntimeState.RUNNING)
        self.host=RuntimeHost(self.old,ready_state='running',module_types=(9,10,15),announce=True,
                              callback_backend=self.callback_backend)
        self.ports=self.host.start(0,0)
        self.resources.callback(self.host.close)
        self.output=self.resources.enter_context(FrameLease(('lip-v1','lip')))
        self.client=self.resources.enter_context(open_registration(self.ports[0],71,'linux'))
        self.assertEqual(self.client.connect(),0)
        self.handles={}
        for kind in (9,10,15):
            status,handle=self.client.create_module(kind)
            self.assertEqual(status,0)
            self.handles[kind]=handle
            self.assertEqual(self.client.module_command(ModuleCommand.INITIALIZE,handle),0)
            self.assertEqual(self.client.module_command(ModuleCommand.START,handle),0)
        for kind in (10,15):
            self.assertEqual(self.client.link_modules(self.handles[9],self.handles[kind]),0)

    def publish(self,sequence,weight=.25):
        for wire in (LipWireV1,LipWire):
            frame=wire()
            frame.frame=sequence
            frame.time=sequence*8
            frame.weights[0]=weight
            self.output(frame,preview=bytes([sequence&255])*320000)

    def replace(self):
        self.old.state=FacialRuntimeState.CLOSED
        self.output.close()
        self.output=self.resources.enter_context(FrameLease(('lip-v1','lip')))
        self.new=SimpleNamespace(state=FacialRuntimeState.RUNNING)
        self.host.replace_service(self.new)

    def read(self,kind):
        fields=(0,2,3)
        request=RuntimeRequestHeader(71,23,17,self.handles[kind],len(fields)).encode()
        request+=b''.join(struct.pack('<2xH20x',field) for field in fields)
        transport=self.client.backend.transport
        transport.send_request(request)
        reply=transport.receive_callback(time.monotonic()+1)
        return struct.unpack_from('<i',reply,2)[0],reply[6+24*len(fields):]

    def subscribe(self,kind):
        status,info=self.client.get_module_info(self.handles[kind])
        self.assertEqual(status,0)
        port=struct.unpack_from('<H',info.record,12)[0]
        peer=self.resources.enter_context(socket.create_connection(('127.0.0.1',port),timeout=1))
        reader=self.resources.enter_context(peer.makefile('rb'))
        peer.sendall(bytes.fromhex('0053500000210000'))
        self.assertEqual(reader.read(8),bytes.fromhex('0053500000200000'))
        return peer,reader,port

    def callback(self,reader,kind):
        length=struct.unpack('>Q',reader.read(8))[0]
        count=27 if kind==10 else 60
        self.assertEqual(length,count*4+320008)
        payload=reader.read(length)
        weight=struct.unpack_from('<f',payload)[0]
        sequence=struct.unpack_from('<i',payload,count*4+320000)[0]
        return sequence,weight


class FacialRecoveryTests(FacialRecoveryFixture):
    def test_both_predictor_callbacks_and_handles_resume_on_the_same_ports(self):
        announcement=Path(self.directory,'lip.ports').read_bytes()
        self.publish(81)
        subscribers={kind:self.subscribe(kind) for kind in (10,15)}
        for kind,(_,reader,_) in subscribers.items():
            self.assertEqual(self.callback(reader,kind),(81,.25))
        self.old.state=FacialRuntimeState.CLOSED
        self.output.close()
        for kind,(peer,_,_) in subscribers.items():
            self.assertEqual(self.read(kind),(13,b''))
            self.assertEqual(self.client.get_module_info(self.handles[kind])[1].record[4],3)
            self.assertFalse(select.select([peer],[],[],.025)[0])
        self.replace()
        for kind in (10,15):self.assertEqual(self.read(kind),(13,b''))
        self.publish(1,.75)  # Capture sequence restarts; publication identity is fresh.
        for kind,(_,reader,port) in subscribers.items():
            status,payload=self.read(kind)
            self.assertEqual(status,0)
            self.assertEqual(struct.unpack_from('<f',payload)[0],.75)
            self.assertEqual(self.callback(reader,kind),(1,.75))
            self.assertEqual(self.client.create_module(kind),(0,self.handles[kind]))
            info=self.client.get_module_info(self.handles[kind])[1]
            self.assertEqual(struct.unpack_from('<H',info.record,12)[0],port)
        self.assertEqual(self.host.context_count,1)
        self.assertEqual(self.host.ports,self.ports)
        self.assertEqual(Path(self.directory,'lip.ports').read_bytes(),announcement)

    def test_reads_crossing_a_facial_producer_replacement_reject_the_old_frame(self):
        self.publish(81)
        def interrupted(*args,**kwargs):
            previous=_read_output_frame(*args,**kwargs)
            self.replace()
            self.publish(1,.75)
            return previous
        with patch('sranipal_linux.runtime_host._read_output_frame',side_effect=interrupted):
            self.assertEqual(self.read(15),(13,b''))
        for kind in (10,15):
            status,payload=self.read(kind)
            self.assertEqual(status,0)
            self.assertEqual(struct.unpack_from('<f',payload)[0],.75)

    def test_expired_output_pauses_existing_handles_and_callback_connections(self):
        with patch('sranipal_linux.frames.time.monotonic_ns',return_value=time.monotonic_ns()-1_000_000_000):
            self.publish(81)
        subscribers={kind:self.subscribe(kind) for kind in (10,15)}
        for kind,(peer,_,_) in subscribers.items():
            self.assertEqual(self.read(kind),(13,b''))
            self.assertFalse(select.select([peer],[],[],.025)[0])
        self.publish(82,.75)
        for kind,(_,reader,_) in subscribers.items():
            self.assertEqual(self.read(kind)[0],0)
            self.assertEqual(self.callback(reader,kind),(82,.75))

    def test_initialized_native_lip_versions_recover_without_initial_being_called_again(self):
        library=os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:self.skipTest('native SDK test library not selected')
        native=C.CDLL(library)
        native.Initial.argtypes=[C.c_int32,C.c_void_p]
        native.Release.argtypes=[C.c_int32]
        native.GetStatus.argtypes=[C.c_int32,C.POINTER(C.c_int32)]
        native.GetLipData.argtypes=[C.POINTER(LipDataV1)]
        native.GetLipData_v2.argtypes=[C.POINTER(LipDataV2)]
        getters=((1,native.GetLipData,LipDataV1),(3,native.GetLipData_v2,LipDataV2))
        with patch.dict(os.environ,SRANIPAL_LINUX_MASTER_PORT=str(self.ports[0])):
            native.SRanipalLinux_DestroyRuntimeConnection()
            try:
                for kind,_,_ in getters:self.assertEqual(native.Initial(kind,None),0)
                self.publish(81)
                for _,getter,frame_type in getters:
                    frame=frame_type()
                    self.assertEqual(getter(C.byref(frame)),0)
                    self.assertEqual((frame.frame,frame.weights[0]),(81,.25))
                self.old.state=FacialRuntimeState.CLOSED
                self.output.close()
                status=C.c_int32(-99)
                self.assertEqual(native.GetStatus(1,C.byref(status)),0)
                self.assertEqual(status.value,1)
                for _,getter,frame_type in getters:
                    frame=frame_type()
                    frame.frame=456
                    self.assertEqual(getter(C.byref(frame)),13)
                    self.assertEqual(frame.frame,456)
                self.replace()
                self.publish(1,.75)
                for _,getter,frame_type in getters:
                    frame=frame_type()
                    self.assertEqual(getter(C.byref(frame)),0)
                    self.assertEqual((frame.frame,frame.weights[0]),(1,.75))
                self.assertEqual(native.GetStatus(1,C.byref(status)),0)
                self.assertEqual(status.value,2)
                self.assertEqual(self.host.context_count,2)  # Python and retained native consumers.
            finally:
                for kind,_,_ in getters:native.Release(kind)
                native.SRanipalLinux_DestroyRuntimeConnection()


class PythonCallbackReadRaceTests(FacialRecoveryFixture):
    # Inject replacement at the Python subscriber's file-read boundary.
    callback_backend = 'python'

    def test_a_callback_read_crossing_replacement_skips_the_previous_producer(self):
        self.publish(81)
        changed=[]
        def interrupted(*args,**kwargs):
            previous=_read_output_frame(*args,**kwargs)
            if not changed:
                changed.append(True)
                self.replace()
                self.publish(1,.75)
            return previous
        with patch('sranipal_linux.runtime_host._read_output_frame',side_effect=interrupted):
            _,reader,_=self.subscribe(15)
            self.assertEqual(self.callback(reader,15),(1,.75))

    def test_first_recovered_callback_is_not_lost_when_the_generation_changes_before_read(self):
        self.publish(81)
        changed=[]
        def interrupted(*args,**kwargs):
            if not changed:
                changed.append(True)
                self.replace()
                self.publish(1,.75)
            return _read_output_frame(*args,**kwargs)
        with patch('sranipal_linux.runtime_host._read_output_frame',side_effect=interrupted):
            _,reader,_=self.subscribe(15)
            self.assertEqual(self.callback(reader,15),(1,.75))

    def test_external_face_reads_and_callbacks_are_independent_of_eye_replacement(self):
        self.publish(81)
        def eye_service():return SimpleNamespace(state=SimpleNamespace(value='streaming'))
        with ExitStack() as resources:
            host=RuntimeHost(eye_service(),external_face=True,callback_backend=self.callback_backend)
            master,_=host.start(0,0)
            resources.callback(host.close)
            client=resources.enter_context(open_registration(master,72,'linux'))
            self.assertEqual(client.connect(),0)
            status,handle=client.create_module(15)
            self.assertEqual(status,0)
            self.assertEqual(client.module_command(ModuleCommand.INITIALIZE,handle),0)
            self.assertEqual(client.module_command(ModuleCommand.START,handle),0)
            context=next(iter(host._contexts))
            changed=[]
            def interrupted(*args,**kwargs):
                frame=_read_output_frame(*args,**kwargs)
                if not changed:
                    changed.append(True)
                    host.service.state.value='closed'
                    host.replace_service(eye_service())
                return frame
            with patch('sranipal_linux.runtime_host._read_output_frame',side_effect=interrupted):
                status,parts=context.output_fields(handle,[0])
                self.assertEqual(status,0)
                self.assertEqual(struct.unpack_from('<f',parts[0])[0],.25)
                changed.clear()
                status,info=client.get_module_info(handle)
                self.assertEqual(status,0)
                port=struct.unpack_from('<H',info.record,12)[0]
                peer=resources.enter_context(socket.create_connection(('127.0.0.1',port),timeout=1))
                reader=resources.enter_context(peer.makefile('rb'))
                peer.sendall(bytes.fromhex('0053500000210000'))
                self.assertEqual(reader.read(8),bytes.fromhex('0053500000200000'))
                self.assertEqual(self.callback(reader,15),(81,.25))
            self.assertEqual((host._eye_generation,host._face_generation),(2,0))

if __name__=='__main__':unittest.main()
