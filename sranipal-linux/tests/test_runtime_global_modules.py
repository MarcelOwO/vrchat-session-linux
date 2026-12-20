"""Wire lifecycle coverage with synthetic producers and temporary publications."""
from contextlib import ExitStack
import os
import select
import socket
import struct
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sranipal_linux.frames import EYE_IMAGE_END, EyeDataV2, LipWire, LipWireV1, publish
from sranipal_linux.runtime_host import RuntimeHost, _read_output_frame
from sranipal_linux.runtime_protocol import ModuleCommand as Command, RuntimeRequestHeader
from sranipal_linux.runtime_tcp import RuntimeRequestChannel


class WireClient:
    """Raw requests deliberately bypass RuntimeConnection's local created flag."""

    def __init__(self, port, pid):
        self.channel = RuntimeRequestChannel(port, 2)
        self.pid = pid
        self.sequence = 0

    def close(self):
        self.channel.close()

    def request(self, command, *fields, payload=b'', sequence=None):
        if sequence is None:
            sequence = (self.sequence + 1) & 0xffff
        self.sequence = sequence
        packet = RuntimeRequestHeader(self.pid, sequence, int(command), *fields).encode() + payload
        self.channel.send_request(packet)
        reply = self.channel.receive_callback(time.monotonic() + 2)
        received, status = struct.unpack_from('<Hi', reply)
        if received != sequence:
            raise AssertionError(f'Unexpected response sequence {received}, expected {sequence}')
        return status, reply[6:]

    def register(self):
        return self.request(1, payload=b'global-lifecycle-test')[0]

    def create(self, kind):
        status, payload = self.request(10, kind)
        return status, struct.unpack('<i', payload)[0]

    def command(self, command, handle):
        return self.request(command, handle)[0]

    def info(self, handle):
        return self.request(21, handle, payload=bytes(20))

    def output(self, handle, fields, *, sequence=None):
        descriptors = b''.join(struct.pack('<2xH20x', field) for field in fields)
        status, payload = self.request(17, handle, len(fields), payload=descriptors, sequence=sequence)
        return status, payload[24 * len(fields):]


class GlobalModuleTests(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        directory = self.resources.enter_context(tempfile.TemporaryDirectory())
        self.resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory))
        self.runtime = SimpleNamespace(association='htc-buffer', publish_eye_image=True,
                                       state=SimpleNamespace(value='running'), set_prediction_bypass=Mock())
        service = SimpleNamespace(state=SimpleNamespace(value='streaming'), runtime=self.runtime)
        self.host = RuntimeHost(service)
        self.master, _ = self.host.start(0, 0)
        self.resources.callback(self.host.close)

    def client(self, pid, *, registered=True):
        client = WireClient(self.master, pid)
        self.resources.callback(client.close)
        if registered:
            self.assertEqual(client.register(), 0)
        return client

    def create_initialized(self, client, kind=11):
        status, handle = client.create(kind)
        self.assertEqual(status, 0)
        self.assertEqual(client.command(Command.INITIALIZE, handle), 0)
        return handle

    def state(self, client, handle):
        status, record = client.info(handle)
        self.assertEqual(status, 0)
        self.assertEqual(len(record), 20)
        return struct.unpack_from('<h', record, 4)[0]

    def publish_eye(self, sequence):
        frame = EyeDataV2()
        frame.frame_sequence = sequence
        frame.timestamp = sequence * 8
        publish(frame, eye_aux=bytes(EYE_IMAGE_END) + struct.pack('<30f', *range(30)))

    def test_link_zero_and_one_attach_and_minus_one_detaches(self):
        client = self.client(101)
        _, camera = client.create(11)
        _, predictor = client.create(14)
        self.assertEqual(client.request(16, camera, predictor, 2)[0],1013)
        self.assertEqual(client.request(16, camera, predictor, 1)[0],1014)
        for handle in (camera,predictor):
            self.assertEqual(client.command(Command.INITIALIZE,handle),0)
            self.assertEqual(client.command(Command.START,handle),0)
        for mode in (0,1):
            self.assertEqual(client.request(16,camera,predictor,mode)[0],0)
            self.assertEqual(self.host.tracking_status_modules()[0],{14})
            self.assertEqual(client.request(16,camera,predictor,0xffff)[0],0)
            self.assertEqual(self.host.tracking_status_modules()[0],set())

    def test_native_library_unload_does_not_send_global_destroy(self):
        import subprocess
        import sys
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        client = self.client(101)
        camera = self.create_initialized(client)
        self.assertEqual(client.command(Command.START,camera),0)
        script = ('import ctypes,os,sys; lib=ctypes.CDLL(sys.argv[1]); '
                  'lib.Initial.argtypes=[ctypes.c_int32,ctypes.c_void_p]; '
                  'assert lib.Initial(2,None)==0; print(os.getpid())')
        child = subprocess.run([sys.executable,'-c',script,library],
            env=dict(os.environ,SRANIPAL_LINUX_MASTER_PORT=str(self.master),
                     SRANIPAL_LINUX_HID_NODE='frame',SRANIPAL_LINUX_EYE_ENABLED='1'),
            capture_output=True,text=True,timeout=5,check=True)
        self.assertGreater(int(child.stdout.strip()),0)
        self.assertEqual(self.state(client,camera),2)
        self.assertEqual(client.create(11),(0,camera))
        self.assertIn(14,self.host._module_registry.modules)

    def running_pair(self):
        reader = self.client(101)
        writer = self.client(101)
        camera = self.create_initialized(reader)
        prediction = self.create_initialized(reader, 14)
        for handle in (camera, prediction):
            self.assertEqual(reader.command(Command.START, handle), 0)
        self.assertEqual(reader.request(16, camera, prediction, 1)[0], 0)
        self.publish_eye(41)
        return reader, writer, camera, prediction

    def wait_context_count(self, expected):
        deadline = time.monotonic() + 2
        while self.host.context_count != expected and time.monotonic() < deadline:
            time.sleep(.002)
        self.assertEqual(self.host.context_count, expected)

    def test_distinct_pids_share_handle_but_keep_independent_start_owners(self):
        first, second = self.client(101), self.client(202)
        handle = self.create_initialized(first)
        self.assertEqual(second.create(11), (0, handle))
        self.assertEqual(self.state(second, handle), 1)
        for client in (first, second):
            self.assertEqual(client.command(Command.START, handle), 0)
        self.assertEqual(first.command(Command.STOP, handle), 0)
        self.assertEqual(self.state(first, handle), 2)
        self.assertEqual(self.host._module_registry.owners[handle], {202})
        self.assertEqual(second.command(Command.STOP, handle), 0)
        self.assertEqual(self.state(first, handle), 3)

    def test_repeated_starts_across_two_connections_with_same_pid_are_one_owner(self):
        first, second = self.client(101), self.client(101)
        handle = self.create_initialized(first)
        for client in (first, first, second, second):
            self.assertEqual(client.command(Command.START, handle), 0)
        self.assertEqual(self.host._module_registry.owners[handle], {101})
        self.assertEqual(second.command(Command.STOP, handle), 0)
        self.assertEqual(self.state(first, handle), 3)
        self.assertEqual(first.command(Command.STOP, handle), 0)
        self.assertEqual(first.create(11), (0, handle))

    def test_unregistered_wire_peer_can_use_an_existing_global_context(self):
        raw = self.client(202, registered=False)
        self.assertEqual(raw.create(11), (-2, -(1 << 31)))
        self.assertEqual(raw.info(0)[0], -2)
        first = self.client(101)
        handle = self.create_initialized(first)
        self.assertEqual(raw.create(11), (0, handle))
        self.assertEqual(self.state(raw, handle), 1)
        status, predictor = raw.create(14)
        self.assertEqual(status, 0)
        self.assertEqual(self.state(first, predictor), 0)
        self.assertEqual(raw.command(Command.INITIALIZE, predictor), 0)
        self.assertEqual(raw.command(Command.START, predictor), 0)
        self.assertEqual(self.host.context_count, 1)
        self.assertEqual(self.host._module_registry.owners[predictor], {202})

    def test_transport_eof_retains_global_modules_owners_and_output(self):
        first = self.client(101)
        handle = self.create_initialized(first)
        self.assertEqual(first.command(Command.START, handle), 0)
        first.close()
        self.wait_context_count(0)
        self.assertTrue(self.host._module_registry.context_active)
        self.assertEqual(self.host._module_registry.owners[handle], {101})
        self.publish_eye(41)
        observer = self.client(202, registered=False)
        self.assertEqual(observer.create(11), (0, handle))
        self.assertEqual(self.state(observer, handle), 2)
        self.assertEqual(observer.output(handle, [1])[1], struct.pack('<i', 41))
        self.assertEqual(observer.command(Command.STOP, handle), 0)
        self.assertEqual(self.state(observer, handle), 2)
        # A replacement connection with the original PID can release its key.
        replacement = self.client(101)
        self.assertEqual(replacement.command(Command.STOP, handle), 0)
        self.assertEqual(self.state(observer, handle), 3)

    def test_explicit_wire_destroy_is_global_and_new_context_restarts_ids(self):
        first, second = self.client(101), self.client(202)
        camera = self.create_initialized(first)
        prediction = self.create_initialized(second, 14)
        self.assertEqual(first.command(Command.START, camera), 0)
        self.assertEqual(second.command(Command.START, prediction), 0)
        self.assertEqual(first.request(2)[0], 0)
        self.assertEqual(second.info(camera)[0], -2)
        self.assertEqual(second.create(14), (-2, -(1 << 31)))
        self.assertEqual(second.command(Command.START, prediction), -2)
        self.assertEqual(self.host._module_registry.owners, {})
        self.assertEqual(second.register(), 0)
        self.assertEqual(second.create(14), (0, 0))
        self.assertEqual(second.info(prediction)[0], 1011)
        self.assertEqual(self.state(first, 0), 0)

    def test_links_and_predictor_settings_survive_stop_release_but_not_destroy(self):
        first, second, camera, prediction = self.running_pair()
        self.assertEqual(first.request(20, prediction, 0, 0, payload=b'\x01')[0], 0)
        self.runtime.set_prediction_bypass.assert_called_with(14, True)
        self.runtime.set_prediction_bypass.reset_mock()
        initial_generation = self.host._v2_generation
        for command in (Command.STOP, Command.RELEASE):
            self.assertEqual(second.command(command, prediction), 0)
        self.assertEqual(self.state(first, prediction), 4)
        self.assertIn((camera, prediction), self.host._module_registry.links)
        self.assertTrue(self.host._prediction_bypass[14])
        self.assertEqual(self.host._v2_generation, initial_generation)
        self.runtime.set_prediction_bypass.assert_not_called()
        self.assertEqual(first.command(Command.INITIALIZE, prediction), 0)
        self.assertEqual(first.command(Command.START, prediction), 0)
        self.assertEqual(self.host.tracking_status_modules()[0], {14})
        self.assertEqual(second.command(Command.DESTROY, prediction), 0)
        self.assertNotIn((camera, prediction), self.host._module_registry.links)
        self.assertFalse(self.host._prediction_bypass[14])
        self.assertEqual(self.host._v2_generation, initial_generation + 1)
        self.runtime.set_prediction_bypass.assert_called_once_with(14, False)
        self.assertEqual(first.info(prediction)[0], 1011)

    def test_output_and_size_gates_follow_original_module_lifecycle(self):
        """Every supported plugin uses the same API state gates and error wire format."""
        self.host.close()
        self.host = RuntimeHost(self.host.service, module_types=(9, 10, 11, 12, 14, 15))
        self.master, _ = self.host.start(0, 0)
        self.resources.callback(self.host.close)
        client = self.client(101)
        for kind in self.host.module_types:
            with self.subTest(kind=kind):
                status, handle = client.create(kind)
                self.assertEqual(status, 0)
                field = 1 if kind in (9, 11) else 2
                descriptors = struct.pack('<2xH20x', field)

                def query(command):
                    return client.request(command, handle, 1, payload=descriptors)

                def check(state):
                    self.assertEqual(self.state(client, handle), state)
                    self.publish_eye(41)
                    for cls in (LipWireV1, LipWire):
                        frame = cls()
                        frame.frame = 41
                        publish(frame)
                    size_status, size_payload = query(18)
                    self.assertEqual(size_status, -1 if state == 0 else 0)
                    if state == 0:
                        self.assertEqual(size_payload, b'')
                    else:
                        self.assertEqual(len(size_payload), 24)
                        self.assertEqual(struct.unpack_from('<Q', size_payload, 8)[0], 4)
                    data_status, data_payload = query(17)
                    self.assertEqual(data_status, 0 if state == 2 else -1)
                    if state == 2:
                        self.assertEqual(data_payload[24:], struct.pack('<i', 41))
                    else:
                        self.assertEqual(data_payload, b'')

                check(0)
                for command, state in ((Command.INITIALIZE, 1), (Command.START, 2),
                                       (Command.STOP, 3), (Command.START, 2),
                                       (Command.STOP, 3), (Command.RELEASE, 4),
                                       (Command.INITIALIZE, 1), (Command.START, 2)):
                    self.assertEqual(client.command(command, handle), 0)
                    check(state)
                self.assertEqual(client.command(Command.DESTROY, handle), 0)
                for command in (17, 18):
                    self.assertEqual(query(command), (1011, b''))
        self.assertEqual(client.request(2)[0], 0)
        for command in (17, 18):
            self.assertEqual(query(command), (-2, b''))

    def test_in_flight_reads_reject_stop_destroy_and_stop_restart(self):
        reader, writer, camera, _ = self.running_pair()
        for action in ('stop', 'stop-restart', 'destroy'):
            with self.subTest(action=action):
                self.assertEqual(writer.command(Command.START, camera), 0)
                self.publish_eye(41)

                def interrupted_read(*args, **kwargs):
                    frame = _read_output_frame(*args, **kwargs)
                    if action == 'destroy':
                        self.assertEqual(writer.command(Command.DESTROY, camera), 0)
                    else:
                        self.assertEqual(writer.command(Command.STOP, camera), 0)
                        if action == 'stop-restart':
                            self.assertEqual(writer.command(Command.START, camera), 0)
                    return frame

                with patch('sranipal_linux.runtime_host._read_output_frame', side_effect=interrupted_read):
                    self.assertEqual(reader.output(camera, [3]), (13, b''))

    def test_repeated_output_fields_keep_each_requested_descriptor_and_payload(self):
        reader, _, camera, prediction = self.running_pair()
        for handle, fields, values in ((camera, [1, 2, 1], [41, 328, 41]),
                                       (prediction, [2, 3, 2], [41, 328, 41])):
            with self.subTest(handle=handle):
                descriptors = b''.join(struct.pack('<2xH20x', field) for field in fields)
                for command in (17, 18):
                    status, payload = reader.request(command, handle, 3, payload=descriptors)
                    self.assertEqual(status, 0)
                    self.assertEqual(len(payload), 72 + (12 if command == 17 else 0))
                    for index, field in enumerate(fields):
                        self.assertEqual(struct.unpack_from('<H', payload, 24*index+2)[0], field)
                        self.assertEqual(struct.unpack_from('<Q', payload, 24*index+8)[0], 4)
                    if command == 17:
                        self.assertEqual(payload[72:], struct.pack('<3i', *values))

    def test_split_reads_reject_stop_and_stop_restart_even_if_next_output_is_running(self):
        reader, writer, camera, prediction = self.running_pair()
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.assertEqual(writer.command(Command.START, camera), 0)
                self.publish_eye(41)
                self.assertEqual(reader.output(camera, [3], sequence=100)[0], 0)
                self.assertEqual(writer.command(Command.STOP, camera), 0)
                if restart:
                    self.assertEqual(writer.command(Command.START, camera), 0)
                self.publish_eye(42)
                self.assertEqual(reader.output(prediction, [2, 3, 0], sequence=101), (13, b''))
                # A later independent request can read the current predictor.
                self.assertEqual(reader.output(prediction, [2], sequence=102), (0, struct.pack('<i', 42)))

    def test_split_predictor_read_rejects_destroyed_camera_even_after_link_removed(self):
        reader, writer, camera, prediction = self.running_pair()
        self.assertEqual(reader.output(camera, [3], sequence=100)[0], 0)
        self.assertEqual(writer.command(Command.DESTROY, camera), 0)
        self.publish_eye(42)
        self.assertEqual(reader.output(prediction, [2, 3, 0], sequence=101), (13, b''))
        self.assertEqual(reader.output(prediction, [2], sequence=102), (0, struct.pack('<i', 42)))

    def test_callback_only_resets_when_its_output_lifetime_changes(self):
        first, second = self.client(101), self.client(202)
        camera = self.create_initialized(first)
        self.assertEqual(first.command(Command.START, camera), 0)
        status, record = first.info(camera)
        self.assertEqual(status, 0)
        port = struct.unpack_from('<H', record, 12)[0]
        peer = self.resources.enter_context(socket.create_connection(('127.0.0.1', port), timeout=2))
        reader = self.resources.enter_context(peer.makefile('rb'))
        peer.sendall(bytes.fromhex('0053500000210000'))
        self.assertEqual(reader.read(8), bytes.fromhex('0053500000200000'))

        def next_sequence():
            size = struct.unpack('>Q', reader.read(8))[0]
            payload = reader.read(size)
            self.assertEqual(size, 20208)
            return struct.unpack_from('<i', payload, 20000)[0]

        self.publish_eye(41)
        self.assertEqual(next_sequence(), 41)
        self.assertEqual(second.command(Command.START, camera), 0)
        self.assertFalse(select.select([peer], [], [], .04)[0], 'Joining owner repeated the camera frame')
        self.assertEqual(second.command(Command.STOP, camera), 0)
        self.assertFalse(select.select([peer], [], [], .04)[0], 'Leaving owner repeated the camera frame')
        self.host.module_types = (9, 11, 12, 14)
        for kind in (9, 14):
            unrelated = self.create_initialized(second, kind)
            for command in (Command.START, Command.STOP, Command.RELEASE, Command.DESTROY):
                self.assertEqual(second.command(command, unrelated), 0)
                self.assertFalse(select.select([peer], [], [], .04)[0],
                                 f'Unrelated module {kind} lifecycle repeated the camera frame')
        self.publish_eye(42)
        self.assertEqual(next_sequence(), 42)
        self.assertEqual(first.command(Command.STOP, camera), 0)
        self.publish_eye(43)
        self.assertFalse(select.select([peer], [], [], .04)[0])
        self.assertEqual(first.command(Command.START, camera), 0)
        self.assertEqual(next_sequence(), 43)
        # Linux retires subscriptions with their context lifetime, even when a
        # new context reuses handle zero. A new subscription gets its snapshot.
        self.assertEqual(first.request(2)[0], 0)
        self.assertEqual(reader.read(1), b'')
        self.assertEqual(first.register(), 0)
        self.assertEqual(self.create_initialized(first), camera)
        self.assertEqual(first.command(Command.START, camera), 0)
        status, record = first.info(camera)
        self.assertEqual(status, 0)
        port = struct.unpack_from('<H', record, 12)[0]
        peer = self.resources.enter_context(socket.create_connection(('127.0.0.1', port), timeout=2))
        reader = self.resources.enter_context(peer.makefile('rb'))
        peer.sendall(bytes.fromhex('0053500000210000'))
        self.assertEqual(reader.read(8), bytes.fromhex('0053500000200000'))
        self.assertEqual(next_sequence(), 43)


if __name__ == '__main__':
    unittest.main()
