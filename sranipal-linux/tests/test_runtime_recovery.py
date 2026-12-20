"""Client continuity across a simulated, identity-checked eye producer replacement."""
from contextlib import ExitStack
import os
from pathlib import Path
import struct
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sranipal_linux.frames import EyeDataV2, LipWire, EYE_IMAGE_END, publish
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleCommand, RuntimeRequestHeader
from sranipal_linux.runtime_tcp import open_registration


def service(mode='htc-buffer'):
    return SimpleNamespace(state=SimpleNamespace(value='streaming'),
        runtime=SimpleNamespace(association=mode, publish_eye_image=mode!='wearable-only',
                                state=SimpleNamespace(value='running'), set_prediction_bypass=Mock()))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.directory = self.resources.enter_context(tempfile.TemporaryDirectory())
        self.resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=self.directory))
        self.old = service()
        self.host = RuntimeHost(self.old, external_face=True, announce=True)
        self.ports = self.host.start(0,0)
        self.resources.callback(self.host.close)
        self.client = self.resources.enter_context(open_registration(self.ports[0],7,'linux'))
        self.assertEqual(self.client.connect(),0)
        self.camera = self.create(11)
        self.predictor = self.create(14)
        self.assertEqual(self.client.link_modules(self.camera,self.predictor),0)

    def create(self,kind):
        status, handle = self.client.create_module(kind)
        self.assertEqual(status,0)
        self.assertEqual(self.client.module_command(ModuleCommand.INITIALIZE,handle),0)
        self.assertEqual(self.client.module_command(ModuleCommand.START,handle),0)
        return handle

    def read(self,module,sequence,fields):
        request = RuntimeRequestHeader(7,sequence,17,module,len(fields)).encode()
        request += b''.join(struct.pack('<2xH20x',field) for field in fields)
        transport = self.client.backend.transport
        transport.send_request(request)
        reply = transport.receive_callback(time.monotonic()+1)
        self.assertEqual(struct.unpack_from('<H',reply)[0],sequence)
        return struct.unpack_from('<i',reply,2)[0], reply[6+24*len(fields):]

    def eye(self,sequence):
        frame = EyeDataV2()
        frame.frame_sequence = sequence
        publish(frame,eye_aux=bytes(EYE_IMAGE_END)+struct.pack('<30f',*range(30)))

    def test_existing_clients_keep_face_output_and_resume_eye_without_registration(self):
        ports_file = Path(self.directory,'eye.ports').read_bytes()
        face = LipWire()
        face.weights[0] = .25
        publish(face)
        facial = self.create(15)
        self.eye(81)
        self.assertEqual(self.read(self.camera,50,[3])[0],0)
        self.old.state.value = 'closed'
        self.assertEqual(self.client.get_module_info(self.camera)[1].record[4],3)
        self.assertEqual(self.read(self.predictor,51,[2,3,0]),(13,b''))
        face.frame = 2
        face.weights[0] = .75
        publish(face)
        status, weights = self.read(facial,52,[0])
        self.assertEqual(status,0)
        self.assertEqual(struct.unpack_from('<f',weights)[0],.75)
        recovered = service()
        self.host.replace_service(recovered)
        self.eye(82)
        self.assertEqual(self.client.get_module_info(self.camera)[1].record[4],2)
        self.assertEqual(self.read(self.predictor,53,[2])[1],struct.pack('<i',82))
        self.assertEqual(self.host.context_count,1)
        self.assertEqual(self.host.ports,self.ports)
        self.assertEqual(Path(self.directory,'eye.ports').read_bytes(),ports_file)
        self.assertEqual(self.host.tracking_status_modules()[0],{14})

    def test_split_and_in_flight_reads_do_not_leak_previous_producer(self):
        self.eye(90)
        self.assertEqual(self.read(self.camera,40,[3])[0],0)
        self.old.state.value = 'closed'
        recovered = service()
        self.host.replace_service(recovered)
        self.eye(91)
        # The pending SDK call already copied camera data from producer 90.
        # Reject its continuation rather than combining it with predictor 91.
        self.assertEqual(self.read(self.predictor,41,[2,3,0]),(13,b''))
        self.assertEqual(self.read(self.predictor,42,[2,3,0])[1][:4],struct.pack('<i',91))
        from sranipal_linux.runtime_host import _read_output_frame
        def interrupted_read(*args,**kwargs):
            previous = _read_output_frame(*args,**kwargs)
            recovered.state.value = 'closed'
            self.host.replace_service(service())
            self.eye(92)
            return previous
        with patch('sranipal_linux.runtime_host._read_output_frame',side_effect=interrupted_read):
            self.assertEqual(self.read(self.camera,43,[3]),(13,b''))
        self.assertEqual(self.read(self.predictor,44,[2,3,0])[1][:4],struct.pack('<i',92))

    def test_registered_file_source_expires_at_replacement_and_requires_running_owners(self):
        context = next(iter(self.host._contexts))
        def snapshot():
            return context.eye_snapshot(7, self.camera, self.predictor)
        self.eye(182)
        self.assertEqual(context.eye_image_capability(7, self.camera), (0, True))
        self.assertEqual(context.eye_image_capability(99, self.camera), (-1, False))
        self.assertEqual(context.eye_snapshot(7, self.predictor, self.camera), (1011, b''))
        self.assertEqual(context.eye_snapshot(99, self.camera, self.predictor), (-1, b''))
        self.assertEqual(EyeDataV2.from_buffer_copy(snapshot()[1]).frame_sequence, 182)
        self.old.state.value = 'closed'
        self.assertEqual(snapshot(), (13, b''))
        self.host.replace_service(service('wearable-only'))
        self.assertEqual(context.eye_image_capability(7, self.camera), (0, False))
        self.assertEqual(snapshot(), (13, b''))
        frame = EyeDataV2(frame_sequence=183, timestamp=912)
        frame.verbose.left.openness = 1
        publish(frame, eye_aux=bytes(frame.verbose))
        self.assertEqual(snapshot(), (0, bytes(frame) + bytes(frame.verbose)))
        self.assertEqual(self.client.module_command(ModuleCommand.STOP, self.camera), 0)
        self.assertEqual(snapshot(), (-1, b''))

    def test_predictor_settings_and_capabilities_follow_recovered_mode(self):
        context = next(iter(self.host._contexts))
        self.assertEqual(context.set_bool(self.predictor,0,1),0)
        self.old.state.value = 'closed'
        wearable = service('wearable-only')
        self.host.replace_service(wearable)
        self.assertEqual(self.client.get_module_info(self.predictor)[1].record[4],0)
        self.assertEqual(self.client.create_module(14)[0],1018)
        self.assertEqual(self.host.tracking_status_modules()[0],set())
        wearable.runtime.set_prediction_bypass.assert_not_called()
        wearable.state.value = 'closed'
        recovered = service()
        self.host.replace_service(recovered)
        self.assertEqual(self.client.create_module(14),(0,self.predictor))
        recovered.runtime.set_prediction_bypass.assert_any_call(14,True)
        recovered.state.value = 'closed'
        self.assertEqual(self.client.module_command(ModuleCommand.DESTROY,self.predictor),0)
        again = service()
        self.host.replace_service(again)
        again.runtime.set_prediction_bypass.assert_any_call(14,False)

    def test_replace_rejects_active_old_service_or_unready_new_service(self):
        with self.assertRaisesRegex(RuntimeError,'stopped producer'):
            self.host.replace_service(service())
        self.old.state.value = 'closed'
        new = service()
        new.state.value = 'starting'
        with self.assertRaisesRegex(RuntimeError,'not streaming'):
            self.host.replace_service(new)
        self.assertIs(self.host.service,self.old)

    def test_client_settings_apply_before_recovered_producer_starts(self):
        context = next(iter(self.host._contexts))
        self.assertEqual(context.set_bool(self.predictor,0,1),0)
        self.old.state.value = 'closed'
        preparing = service()
        preparing.state.value = 'new'
        self.host.replace_service(preparing,preparing=True)
        preparing.runtime.set_prediction_bypass.assert_any_call(14,True)
        self.assertEqual(self.client.get_module_info(self.camera)[1].record[4],1)
        self.assertEqual(self.client.module_command(ModuleCommand.DESTROY,self.predictor),0)
        # Retirement during device startup must affect the first recovered frame.
        self.assertEqual(preparing.runtime.set_prediction_bypass.call_args.args,(14,False))

    def test_fallback_during_recovery_updates_existing_host_capabilities(self):
        self.old.state.value = 'closed'
        preparing = service()
        preparing.state.value = 'new'
        self.host.replace_service(preparing,preparing=True)
        preparing.runtime.association = 'wearable-only'
        preparing.runtime.publish_eye_image = False
        preparing.state.value = 'streaming'
        self.assertEqual(self.client.create_module(14)[0],1018)
        self.assertEqual(self.client.get_module_info(self.predictor)[1].record[4],0)
        self.assertEqual(self.host.tracking_status_modules()[0],set())
