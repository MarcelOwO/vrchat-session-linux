import socket
import struct
import unittest
from concurrent.futures import ThreadPoolExecutor

from sranipal_linux.runtime_protocol import RuntimeRequestHeader
from sranipal_linux.runtime_server import ContextRequests, serve_context_connection
from sranipal_linux.runtime_tcp import open_registration


class Backend:
    def __init__(self):
        self.calls = []
        self.status = -2

    def create_context(self, name, option):
        self.calls.append(("create", name, option))
        return self.status

    def destroy_context(self):
        self.calls.append(("destroy",))
        return self.status


class ServerTests(unittest.TestCase):
    def test_tracking_launchers_import_only_runtime_ports(self):
        import contextlib
        import io
        from pathlib import Path
        import tempfile
        from sranipal_linux.eye_service_cli import parser as eye_parser
        from sranipal_linux.lip_service_cli import parser as face_parser

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'SRanipalConfig.ini'
            for parser, options in ((eye_parser,['--device','auto','--channel','0','--info-method','read','--response-profile',
                                                 'platform-service','--clock-method','ctrl1','--sync-interval','5']),
                                    (face_parser,['--packing','native','--version','2','--timestamp','host-monotonic'])):
                cli = parser()
                for encoding in ('utf-8-sig','utf-16'):
                    with self.subTest(parser=parser.__module__,encoding=encoding):
                        path.write_text('[UserConfig]\nEnableEyeTracking=0\n[RuntimeConfig]\r\n'
                                        'RuntimePath=C:\\ignored.exe\r\nPortMaster=1000\r\nPortAlive=1001\r\n',
                                        encoding=encoding)
                        args = cli.parse_args([*options,'--runtime-config',str(path)])
                        self.assertEqual(args.runtime_ports,(1000,1001))
                for profile in ('[DEFAULT]\nPortAlive=4\n[RuntimeConfig]\nPortMaster=3',
                                '[RuntimeConfig]\nPortMaster=3\nPortAlive=3',
                                '[RuntimeConfig]\nPortMaster=65536\nPortAlive=1'):
                    path.write_text(profile)
                    with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                        cli.parse_args([*options,'--runtime-config',str(path)])

    def test_linux_client_and_server_lifecycle(self):
        backend = Backend()
        events = []
        requests = ContextRequests(backend, on_create=events.append, on_destroy=events.append)
        with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
            def serve():
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(2)
                    serve_context_connection(conn, requests)
            worker = pool.submit(serve)
            with open_registration(listener.getsockname()[1], 99, "linux") as client:
                self.assertEqual(client.connect(), -2)
                backend.status = 0
                self.assertEqual(client.connect(), 0)
                self.assertEqual(client.connect(), 0)
            worker.result()
        self.assertEqual(events, [-2, 0, 0])
        self.assertEqual(backend.calls, [("create", "", 0), ("create", "", 0), ("destroy",)])

    def test_response_layout_and_invalid_commands(self):
        backend = Backend()
        server = ContextRequests(backend)
        self.assertEqual(server.handle(RuntimeRequestHeader(123, 65535, 2).encode()),
                         struct.pack("<Hi", 65535, -2))
        for packet in (b"", bytes(14)):
            with self.assertRaises(ValueError):
                server.handle(packet)
        self.assertEqual(backend.calls, [("destroy",)])

    def test_multi_data_errors_return_only_sequence_and_status(self):
        from unittest.mock import Mock
        backend = Mock()
        backend.output_fields.return_value = (13, ())
        server = ContextRequests(backend)
        header = RuntimeRequestHeader(1, 5, 17, 1, 2).encode()
        ids = (2, 0)
        request = bytearray([0xaa] * 48)
        for index, field in enumerate(ids):
            struct.pack_into('<H', request, 24 * index + 2, field)
        self.assertEqual(server.handle(header + request), struct.pack('<Hi', 5, 13))
        backend.output_fields.assert_called_once_with(1, list(ids), sequence=5)
        for invalid in (header + request[:-1], RuntimeRequestHeader(1, 5, 17, 1, 65).encode() + bytes(65 * 24)):
            with self.assertRaises(ValueError):
                server.handle(invalid)
        self.assertEqual(backend.output_fields.call_count, 1)

    def test_size_query_returns_descriptors_without_frame_payload(self):
        from unittest.mock import Mock
        backend = Mock()
        server = ContextRequests(backend)
        header = RuntimeRequestHeader(1, 17, 18, 5, 2).encode()
        request = bytearray([0xba] * 48)
        expected = bytearray(48)
        for offset, field in ((0, 1), (24, 3)):
            for buffer in (request, expected):
                struct.pack_into('<H', buffer, offset + 2, field)
        backend.output_fields.return_value = (1011, ())
        self.assertEqual(server.handle(header + request), struct.pack('<Hi', 17, 1011))
        backend.output_fields.return_value = (0, (320000, 4))
        struct.pack_into('<Q', expected, 8, 320000)
        struct.pack_into('<Q', expected, 32, 4)
        self.assertEqual(server.handle(header + request), struct.pack('<Hi', 17, 0) + expected)
        backend.output_fields.assert_called_with(5, [1, 3], sizes_only=True)

    def test_alive_server_accepts_successive_probes(self):
        import time
        from sranipal_linux.runtime_server import serve_alive_connection
        from sranipal_linux.runtime_tcp import RuntimeRequestChannel

        with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
            def serve():
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(2)
                    serve_alive_connection(conn)
            worker = pool.submit(serve)
            channel = RuntimeRequestChannel(listener.getsockname()[1], 2)
            try:
                for _ in range(2):
                    channel.send_request(b"Are you alive?")
                    self.assertEqual(channel.receive_callback(time.monotonic() + 2), bytes(1))
            finally:
                channel.close()
            worker.result()

    def test_module_information_query_over_registered_channel(self):
        from sranipal_linux.runtime_protocol import ModuleInfo
        class Modules(Backend):
            def get_module_info(self, module_id):
                self.calls.append(module_id)
                record = bytearray(range(20))
                struct.pack_into("<h", record, 4, 3)
                return -7, ModuleInfo(bytes(record))
        backend = Modules()
        backend.status = 0
        with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
            def serve():
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(2)
                    serve_context_connection(conn, ContextRequests(backend))
            worker = pool.submit(serve)
            with open_registration(listener.getsockname()[1], 44, "linux") as client:
                self.assertEqual(client.connect(), 0)
                status, info = client.get_module_info(65535)
                self.assertEqual(status, -7)
                self.assertEqual(info.public_status, 1)
                self.assertEqual(info.record[6:], bytes(range(6, 20)))
            worker.result()
        self.assertEqual(backend.calls, [("create", "", 0), -1, ("destroy",)])

    def test_host_module_handles_are_global_and_reused_by_type(self):
        from types import SimpleNamespace
        from sranipal_linux.runtime_host import RuntimeHost
        service = SimpleNamespace(state=SimpleNamespace(value="streaming"))
        host = RuntimeHost(service)
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        with open_registration(port, 91, "linux") as client:
            self.assertEqual(client.create_module(11), (-2, None))
            self.assertEqual(client.connect(), 0)
            status, module = client.create_module(11)
            self.assertEqual(status, 0)
            self.assertEqual(client.create_module(11), (0, module))
            self.assertEqual(client.create_module(-1), (1, -(1 << 31)))
            status, info = client.get_module_info(module)
            self.assertEqual((status, info.public_status), (0, 0))
            with open_registration(port, 92, "linux") as other:
                self.assertEqual(other.connect(), 0)
                self.assertEqual(other.get_module_info(module)[0], 0)
                self.assertEqual(other.create_module(11), (0, module))

    def test_host_status_requires_running_link_and_resets_v2_on_global_destroy(self):
        from types import SimpleNamespace
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_protocol import ModuleCommand
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        with open_registration(port, 81, 'linux') as a, open_registration(port, 82, 'linux') as b:
            for client in (a, b):
                self.assertEqual(client.connect(), 0)
            _, camera = a.create_module(11)
            _, v2 = a.create_module(14)
            _, other = b.create_module(14)
            self.assertEqual(other, v2)
            _, legacy = a.create_module(12)
            for handle in (camera, v2, legacy):
                self.assertEqual(a.module_command(ModuleCommand.INITIALIZE, handle), 0)
                self.assertEqual(a.module_command(ModuleCommand.START, handle), 0)
            self.assertEqual(host.tracking_status_modules(), (set(), 0))
            self.assertEqual(a.link_modules(camera, v2), 0)
            self.assertEqual(a.link_modules(camera, legacy), 0)
            self.assertEqual(host.tracking_status_modules(), ({12,14}, 0))
            self.assertEqual(a.module_command(ModuleCommand.STOP, camera), 0)
            self.assertEqual(host.tracking_status_modules(), (set(), 0))
            self.assertEqual(a.module_command(ModuleCommand.START, camera), 0)
            self.assertEqual(a.module_command(ModuleCommand.DESTROY, v2), 0)
            self.assertEqual(host.tracking_status_modules(), ({12}, 1))
            self.assertEqual(b.module_command(ModuleCommand.DESTROY, other), 1011)
            self.assertEqual(host.tracking_status_modules(), ({12}, 1))

    def test_wearable_host_exposes_only_measured_camera_fields(self):
        import os
        import tempfile
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from sranipal_linux.frames import EyeDataV2, publish
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_protocol import ModuleCommand

        service = SimpleNamespace(state=SimpleNamespace(value='streaming'),runtime=SimpleNamespace(association='wearable-only'))
        host = RuntimeHost(service)
        port, _ = host.start(0,0)
        self.addCleanup(host.close)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory), open_registration(port,7,'linux') as client:
            self.assertEqual(client.connect(),0)
            for predictor in (12,14):
                self.assertEqual(client.create_module(predictor)[0],1018)
            _, camera = client.create_module(11)
            self.assertEqual(client.module_command(ModuleCommand.INITIALIZE,camera),0)
            self.assertEqual(client.module_command(ModuleCommand.START,camera),0)
            status,info = client.get_module_info(camera)
            self.assertEqual(status,0)
            self.assertGreater(struct.unpack_from('<H',info.record,12)[0],0)
            def read(sequence, fields):
                packet = RuntimeRequestHeader(7,sequence,17,camera,len(fields)).encode()
                transport = client.backend.transport
                transport.send_request(packet+b''.join(struct.pack('<2xH20x',field) for field in fields))
                reply = transport.receive_callback(time.monotonic()+1)
                return struct.unpack_from('<i',reply,2)[0],reply[6+24*len(fields):]
            frame = EyeDataV2()
            frame.frame_sequence,frame.timestamp = 18,40
            frame.verbose.right.openness = .25
            publish(frame,eye_aux=bytes(frame.verbose))
            self.assertEqual(read(5,[3]),(0,bytes(frame.verbose)))
            frame.frame_sequence = 19
            publish(frame,eye_aux=bytes(frame.verbose))
            self.assertEqual(read(6,[1,2]),(0,struct.pack('<2i',18,40)))
            self.assertEqual(read(7,[0,3]),(13,b''))
            self.assertEqual(read(8,[1]),(0,struct.pack('<i',19)))

    def test_split_eye_read_holds_one_fresh_publication_for_linked_predictor(self):
        import os
        import tempfile
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from sranipal_linux.frames import EyeDataV2, EYE_IMAGE_END, publish
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_protocol import ModuleCommand

        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory), open_registration(port, 7, "linux") as client:
            self.assertEqual(client.connect(), 0)
            _, camera = client.create_module(11)
            _, prediction = client.create_module(14)
            for module in (camera, prediction):
                self.assertEqual(client.module_command(ModuleCommand.INITIALIZE, module), 0)
                self.assertEqual(client.module_command(ModuleCommand.START, module), 0)
            self.assertEqual(client.link_modules(camera, prediction), 0)

            def read(module, seq, fields):
                packet = RuntimeRequestHeader(7, seq, 17, module, len(fields)).encode()
                for field in fields:
                    packet += struct.pack('<2xH20x', field)
                transport = client.backend.transport
                transport.send_request(packet)
                reply = transport.receive_callback(time.monotonic()+1)
                self.assertEqual(struct.unpack_from('<H',reply)[0], seq)
                return struct.unpack_from('<i',reply,2)[0], reply[6+24*len(fields):]

            sample = EyeDataV2()
            sample.frame_sequence = 81
            vector = struct.pack('<30f', *range(30))
            publish(sample, eye_aux=bytes(EYE_IMAGE_END)+vector)
            self.assertEqual(read(camera, 65535, [3])[0], 0)
            sample.frame_sequence = 82
            publish(sample)
            status, data = read(prediction, 0, [2,3,0])
            self.assertEqual((status,data), (0,struct.pack('<ii',81,0)+vector))
            self.assertEqual(read(prediction, 1, [2])[1], struct.pack('<i',82))
            publish(sample, eye_aux=bytes(EYE_IMAGE_END)+vector)
            self.assertEqual(read(camera, 2, [3])[0], 0)
            with patch('sranipal_linux.runtime_host.time.monotonic_ns', return_value=time.monotonic_ns()+600_000_000):
                self.assertEqual(read(prediction, 3, [2,3,0]), (13,b''))

    def test_eye_callback_port_follows_module_state_and_fresh_publications(self):
        import os
        import select
        import tempfile
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from sranipal_linux.frames import EyeDataV2, publish
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_protocol import ModuleCommand

        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')))
        master, _ = host.start(0,0)
        self.addCleanup(host.close)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory), open_registration(master,9,'linux') as client:
            self.assertEqual(client.connect(),0)
            _, camera = client.create_module(11)
            rc, info = client.get_module_info(camera)
            self.assertEqual(rc,0)
            port, = struct.unpack_from('<H',info.record,12)
            with socket.create_connection(('127.0.0.1',port), timeout=1) as peer, peer.makefile('rb') as reader:
                peer.sendall(bytes.fromhex('0053500000210000'))
                self.assertEqual(reader.read(8),bytes.fromhex('0053500000200000'))
                frame = EyeDataV2()
                aux = bytes(224) + b'a'*20000
                publish(frame,eye_aux=aux)
                self.assertFalse(select.select([peer],[],[],.04)[0])
                with patch('time.monotonic_ns',return_value=time.monotonic_ns()-1_000_000_000):
                    publish(frame,eye_aux=aux)
                self.assertEqual(client.module_command(ModuleCommand.INITIALIZE,camera),0)
                self.assertEqual(client.module_command(ModuleCommand.START,camera),0)
                self.assertFalse(select.select([peer],[],[],.04)[0])
                Path(directory,'eye.frame').write_bytes(b'partial')
                self.assertFalse(select.select([peer],[],[],.04)[0])
                frame.frame_sequence = 3
                publish(frame,eye_aux=aux)
                length, = struct.unpack('>Q',reader.read(8))
                self.assertEqual(length,20208)
                self.assertEqual(reader.read(length),b'a'*20000+struct.pack('<ii',3,0)+bytes(200))
                self.assertFalse(select.select([peer],[],[],.04)[0])
                self.assertEqual(client.module_command(ModuleCommand.STOP,camera),0)
                publish(frame,eye_aux=aux)
                self.assertFalse(select.select([peer],[],[],.04)[0])

    def test_shared_host_starts_modules_against_their_own_producer(self):
        import os
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from sranipal_linux.frames import LipWire, LipWireV1, publish
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_protocol import ModuleCommand

        service = SimpleNamespace(state=SimpleNamespace(value="starting"))
        host = RuntimeHost(service, external_face=True)
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            with open_registration(port, 96, "linux") as client:
                self.assertEqual(client.connect(), -2)
            publish(LipWire())
            with open_registration(port, 97, "linux") as client:
                self.assertEqual(client.connect(), 0)
                _, camera = client.create_module(9)
                _, predictor = client.create_module(15)
                _, eye = client.create_module(11)
                for handle in (eye, camera, predictor):
                    self.assertEqual(client.module_command(ModuleCommand.INITIALIZE, handle), 0)
                self.assertEqual(client.module_command(ModuleCommand.START, eye), -2)
                self.assertEqual(client.module_command(ModuleCommand.START, camera), 0)
                self.assertEqual(client.module_command(ModuleCommand.START, predictor), 0)
                self.assertEqual(client.module_command(ModuleCommand.STOP, predictor), 0)
                (Path(directory) / 'lip.frame').unlink()
                publish(LipWireV1())
                service.state.value = 'streaming'
                self.assertEqual(client.module_command(ModuleCommand.START, eye), 0)
                self.assertEqual(client.module_command(ModuleCommand.START, predictor), 1023)
                self.assertEqual(client.get_module_info(predictor)[1].public_status, 1)
                publish(LipWire())
                self.assertEqual(client.module_command(ModuleCommand.START, predictor), 0)

    def test_face_camera_callback_uses_active_legacy_producer(self):
        import os
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import patch
        from sranipal_linux.frames import LipWire, LipWireV1, publish
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_protocol import ModuleCommand

        for shared, modules in ((False,(9,10)), (True,(9,10)), (False,(9,))):
            with self.subTest(shared=shared,modules=modules), tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, SRANIPAL_LINUX_FRAME_DIR=directory
            ):
                state = 'starting' if shared else 'streaming'
                host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value=state)),
                                   module_types=modules, external_face=shared)
                master, _ = host.start(0,0)
                try:
                    publish(LipWire(), preview=None if shared or modules==(9,) else bytes(320000))
                    legacy = LipWireV1()
                    legacy.frame, legacy.time = 13, 753
                    image = bytes([92])*320000
                    publish(legacy,preview=image)
                    with open_registration(master,11,'linux') as client:
                        self.assertEqual(client.connect(),0)
                        _, camera = client.create_module(9)
                        self.assertEqual(client.module_command(ModuleCommand.INITIALIZE,camera),0)
                        self.assertEqual(client.module_command(ModuleCommand.START,camera),0)
                        rc, info = client.get_module_info(camera)
                        self.assertEqual(rc,0)
                        port, = struct.unpack_from('<H',info.record,12)
                        with socket.create_connection(('127.0.0.1',port),timeout=1) as peer, peer.makefile('rb') as reader:
                            peer.sendall(bytes.fromhex('0053500000210000'))
                            self.assertEqual(reader.read(8),bytes.fromhex('0053500000200000'))
                            self.assertEqual(struct.unpack('>Q',reader.read(8)),(320008,))
                            self.assertEqual(reader.read(320008),image+struct.pack('<ii',13,753))
                finally:
                    host.close()

    def test_shared_face_camera_switches_to_newest_complete_publication(self):
        import os
        import select
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from sranipal_linux.frames import LipWire, LipWireV1, publish
        from sranipal_linux.runtime_host import _read_output_frame, _serve_subscriber

        versions = ('lip','lip-v1')
        image = bytes([17])*320000
        def emit(record, sequence, pixels):
            record.frame, record.time = sequence, sequence*10
            publish(record,preview=pixels)
        def receive(reader, sequence, pixels):
            self.assertEqual(struct.unpack('>Q',reader.read(8)), (320008,))
            self.assertEqual(reader.read(320008),pixels+struct.pack('<ii',sequence,sequence*10))

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            emit(LipWire(),11,image)
            server, client = socket.socketpair()
            with ThreadPoolExecutor(max_workers=1) as pool, server, client:
                worker = pool.submit(_serve_subscriber, server, 9, lambda kind: True, versions)
                client.settimeout(1)
                with client.makefile('rb') as reader:
                    client.sendall(bytes.fromhex('0053500000210000'))
                    self.assertEqual(reader.read(8),bytes.fromhex('0053500000200000'))
                    receive(reader,11,image)
                    emit(LipWireV1(),12,image)
                    receive(reader,12,image)
                    self.assertEqual(_read_output_frame(9,True,versions).data.frame,12)
                    emit(LipWire(),12,image)
                    self.assertFalse(select.select([client],[],[],.03)[0])
                    changed = bytes([81])*320000
                    emit(LipWireV1(),12,changed)
                    receive(reader,12,changed)
                    Path(directory,'lip-v1.frame').unlink()
                    self.assertFalse(select.select([client],[],[],.03)[0])
                    Path(directory,'lip.frame').write_bytes(b'incomplete')
                    emit(LipWireV1(),13,changed)
                    receive(reader,13,changed)
                    self.assertEqual(_read_output_frame(9,True,versions).data.frame,13)
                client.shutdown(socket.SHUT_RDWR)
                worker.result(timeout=1)

    def test_module_state_and_destroyed_handle_over_tcp(self):
        from types import SimpleNamespace
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_protocol import ModuleCommand as Command
        service = SimpleNamespace(state=SimpleNamespace(value="streaming"))
        host = RuntimeHost(service)
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        with open_registration(port, 95, "linux") as client:
            self.assertEqual(client.connect(), 0)
            _, module = client.create_module(11)
            _, prediction = client.create_module(12)
            for command, expected in ((Command.INITIALIZE, 1), (Command.START, 2),
                                      (Command.STOP, 1), (Command.RELEASE, 0)):
                self.assertEqual(client.module_command(command, module), 0)
                self.assertEqual(client.get_module_info(module)[1].public_status, expected)
                self.assertEqual(client.get_module_info(prediction)[1].public_status, 0)
            self.assertEqual(client.module_command(Command.DESTROY, module), 0)
            _, replacement = client.create_module(11)
            self.assertNotIn(replacement, (module, prediction))
            self.assertEqual(client.module_command(Command.START, module), 1011)
            service.state.value = "stopping"
            self.assertEqual(client.module_command(Command.INITIALIZE, replacement), 0)
            self.assertEqual(client.module_command(Command.START, replacement), -2)
