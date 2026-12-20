import ctypes
import os
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from sranipal_linux.runtime_host import RuntimeHost


def publish_hosted_eye(frame):
    """Supply complete mock camera/predictor outputs for lifecycle checks."""
    import struct
    from sranipal_linux.frames import publish
    values = [float(frame.no_user), 0., frame.verbose.left.openness, frame.verbose.right.openness]
    values.extend(getattr(expression, name) for name in ('wide', 'squeeze', 'frown')
                  for expression in (frame.left_expression, frame.right_expression))
    values.extend([0.] * (30-len(values)))
    publish(frame, eye_aux=bytes(frame.verbose)+struct.pack('<6f', *values[:6])+
            bytes(20000)+struct.pack('<30f', *values))


@unittest.skipUnless(os.getenv("SRANIPAL_TEST_LIBRARY"), "Native library required")
class NativeContextTests(unittest.TestCase):
    def setUp(self):
        hid_mode = patch.dict(os.environ, SRANIPAL_LINUX_HID_NODE="frame")
        hid_mode.start()
        self.addCleanup(hid_mode.stop)

    def test_discovers_live_host_and_rejects_retired_endpoints(self):
        import tempfile
        from contextlib import ExitStack

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        with ExitStack() as cleanup:
            directory = cleanup.enter_context(tempfile.TemporaryDirectory())
            cleanup.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory))
            os.environ.pop("SRANIPAL_LINUX_MASTER_PORT", None)
            os.environ.pop("SRANIPAL_LINUX_ALIVE_PORT", None)
            os.environ["SRANIPAL_LINUX_EYE_ENABLED"] = "1"
            service = SimpleNamespace(state=SimpleNamespace(value="streaming"))
            lip = RuntimeHost(service, module_types=(9,10,15), announce=True)
            eye = RuntimeHost(service, external_face=True, announce=True)
            cleanup.callback(lip.close)
            cleanup.callback(eye.close)
            cleanup.callback(lib.SRanipalLinux_DestroyRuntimeConnection)
            self.assertEqual(lib.CreateRuntimeConnection(), -3)
            lip.start(0, 0)
            eye.start(0, 0)
            self.assertEqual(lib.Initial(2, None), 0)
            self.assertEqual((eye.context_count, lip.context_count), (1,0))
            self.assertEqual(lib.Release(2), 0)
            self.assertEqual(lib.SRanipalLinux_DestroyRuntimeConnection(), 0)
            eye.close()
            self.assertEqual(lib.Initial(3, None), 0)
            self.assertEqual(lip.context_count, 1)
            self.assertEqual(lib.Release(3), 0)
            self.assertEqual(lib.SRanipalLinux_DestroyRuntimeConnection(), 0)
            lip.close()
            self.assertEqual(lib.CreateRuntimeConnection(), -3)
            lip.start(0, 0)
            self.assertEqual(lib.CreateRuntimeConnection(), 0)
            self.assertEqual(lip.context_count, 1)

    def test_crashed_announcing_process_is_no_longer_discoverable(self):
        import select
        import subprocess
        import sys
        import tempfile

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        child_code = """
from types import SimpleNamespace
from sranipal_linux.runtime_host import RuntimeHost
import signal
host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), announce=True)
host.start(0, 0)
print('ready', flush=True)
signal.pause()
"""
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            os.environ.pop("SRANIPAL_LINUX_MASTER_PORT", None)
            with subprocess.Popen([sys.executable, "-c", child_code], stdout=subprocess.PIPE) as child:
                try:
                    self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                    self.assertEqual(child.stdout.readline(), b"ready\n")
                    self.assertEqual(lib.CreateRuntimeConnection(), 0)
                finally:
                    child.kill()
                    child.wait(timeout=5)
                self.assertEqual(lib.CreateRuntimeConnection(), -3)

    def test_host_loss_invalidates_fresh_frames_until_reinitialization(self):
        import tempfile
        from sranipal_linux.frames import EyeDataV2, publish

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        service = SimpleNamespace(state=SimpleNamespace(value="streaming"))
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory):
            os.environ.pop("SRANIPAL_LINUX_MASTER_PORT", None)
            host = RuntimeHost(service, announce=True)
            try:
                host.start(0, 0)
                self.assertEqual(lib.Initial(2, None), 0)
                host.close()
                data = EyeDataV2()
                data.frame_sequence = 42
                publish_hosted_eye(data)
                result = EyeDataV2()
                result.frame_sequence = -1
                self.assertEqual(lib.GetEyeData_v2(ctypes.byref(result)), -2)
                self.assertEqual(result.frame_sequence, -1)
                host.start(0, 0)
                self.assertEqual(lib.Initial(2, None), 0)
                publish_hosted_eye(data)
                self.assertEqual(lib.GetEyeData_v2(ctypes.byref(result)), 0)
                self.assertEqual(result.frame_sequence, 42)
            finally:
                lib.Release(2)
                lib.SRanipalLinux_DestroyRuntimeConnection()
                host.close()

    def test_sdk_activation_waits_for_ready_host_and_reuses_it(self):
        from pathlib import Path
        import tempfile
        import time

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        for profile, module in (("eye", 2), ("lip", 3)):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_AUTOSTART=profile,
                PATH=directory + os.pathsep + os.environ["PATH"]
            ):
                os.environ.pop("SRANIPAL_LINUX_MASTER_PORT", None)
                script = Path(directory)/"systemctl"
                log = Path(directory)/"requests"
                script.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SRANIPAL_LINUX_FRAME_DIR/requests"\n')
                script.chmod(0o700)
                kinds = (11,12,14) if profile == "eye" else (9,10,15)
                host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")),
                                   module_types=kinds, announce=True)
                other_kinds = (9,10,15) if profile == "eye" else (11,12,14)
                other = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")),
                                    module_types=other_kinds, announce=True)
                try:
                    host.start(0,0)
                    host.close()  # A retired endpoint record remains on disk.
                    other.start(0,0)
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        init = pool.submit(lib.Initial, module, None)
                        deadline = time.monotonic()+2
                        while not log.exists() and time.monotonic()<deadline:
                            time.sleep(.01)
                        self.assertTrue(log.exists())
                        create = pool.submit(lib.CreateRuntimeConnection)
                        host.start(0,0)
                        self.assertEqual(init.result(timeout=3),0)
                        self.assertEqual(create.result(timeout=3),0)
                    self.assertEqual((host.context_count,other.context_count),(1,0))
                    self.assertEqual(lib.Release(module),0)
                    self.assertEqual(lib.SRanipalLinux_DestroyRuntimeConnection(),0)
                    self.assertEqual(lib.CreateRuntimeConnection(),0)
                    self.assertEqual((host.context_count,other.context_count),(1,0))
                    self.assertEqual(log.read_text().splitlines(),
                                     [f"--user --no-block --no-ask-password start sranipal-linux-{profile}.service"])
                finally:
                    lib.Release(module)
                    lib.SRanipalLinux_DestroyRuntimeConnection()
                    host.close()
                    other.close()
                script.write_text('#!/bin/sh\nexit 1\n')
                self.assertEqual(lib.CreateRuntimeConnection(),1036)

    def test_combined_face_starts_before_eye_and_survives_eye_host_loss(self):
        from pathlib import Path
        import tempfile
        import time
        from sranipal_linux.frames import EyeDataV2, LipDataV2, LipWire, publish

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        for face_running in (False, True):
            with self.subTest(face_running=face_running), tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_AUTOSTART='both',
                PATH=directory+os.pathsep+os.environ['PATH']
            ):
                os.environ.pop('SRANIPAL_LINUX_MASTER_PORT', None)
                log = Path(directory)/'requests'
                program = Path(directory)/'systemctl'
                program.write_text('#!/bin/sh\necho "$5" >> "$SRANIPAL_LINUX_FRAME_DIR/requests"\n')
                program.chmod(0o700)
                service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
                eye = RuntimeHost(service, external_face=True, announce=True)
                face = RuntimeHost(service, module_types=(9,10,15), announce=True)
                def await_request(unit):
                    deadline = time.monotonic()+2
                    while time.monotonic() < deadline:
                        if log.exists() and unit in log.read_text().splitlines():
                            return
                        time.sleep(.01)
                    self.fail(f'Missing activation request for {unit}')
                try:
                    if face_running:
                        face.start(0,0)
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        init = pool.submit(lib.Initial,3,None)
                        if not face_running:
                            await_request('sranipal-linux-lip.service')
                            face.start(0,0)
                        frame = LipWire()
                        frame.frame, frame.weights[4] = 29, .75
                        publish(frame)
                        self.assertEqual(init.result(timeout=2),0)
                        lip = LipDataV2()
                        self.assertEqual(lib.GetLipData_v2(ctypes.byref(lip)),0)
                        self.assertEqual((lip.frame,lip.weights[4]),(29,.75))
                        self.assertEqual(log.read_text().splitlines() if log.exists() else [],
                                         [] if face_running else ['sranipal-linux-lip.service'])
                        init = pool.submit(lib.Initial,2,None)
                        await_request('sranipal-linux-eye.service')
                        eye.start(0,0)
                        self.assertEqual(init.result(timeout=2),0)
                    gaze = EyeDataV2()
                    gaze.frame_sequence = 17
                    publish_hosted_eye(gaze)
                    self.assertEqual(lib.GetEyeData_v2(ctypes.byref(gaze)),0)
                    self.assertEqual(gaze.frame_sequence,17)
                    self.assertEqual((eye.context_count,face.context_count),(1,0))
                    eye.close()
                    frame.frame, frame.weights[4] = 30, .25
                    publish(frame)
                    self.assertEqual(lib.GetLipData_v2(ctypes.byref(lip)),0)
                    self.assertEqual((lip.frame,lip.weights[4]),(30,.25))
                    self.assertEqual(lib.GetEyeData_v2(ctypes.byref(gaze)),-2)
                finally:
                    lib.Release(2)
                    lib.Release(3)
                    lib.SRanipalLinux_DestroyRuntimeConnection()
                    eye.close()
                    face.close()

    def test_combined_facial_activation_requires_fresh_matching_sdk_version(self):
        from pathlib import Path
        import struct
        import tempfile
        from sranipal_linux.frames import LipDataV1, LipDataV2, LipWire, LipWireV1, publish

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_AUTOSTART='both',
            PATH=directory
        ):
            os.environ.pop('SRANIPAL_LINUX_MASTER_PORT',None)
            os.environ.pop('SRANIPAL_LINUX_RUNTIME_CONFIG',None)
            program = Path(directory)/'systemctl'
            requests = Path(directory)/'requests'
            program.write_text('#!/bin/sh\necho "$5" >> "$SRANIPAL_LINUX_FRAME_DIR/requests"\nexit 1\n')
            program.chmod(0o700)
            try:
                for kind, wire, data, getter, name in (
                    (1, LipWireV1, LipDataV1, lib.GetLipData, 'lip-v1'),
                    (3, LipWire, LipDataV2, lib.GetLipData_v2, 'lip')
                ):
                    with self.subTest(kind=kind):
                        peer_frame = LipWire() if kind==1 else LipWireV1()
                        publish(peer_frame)
                        self.assertEqual(lib.Initial(kind,None),1036)
                        frame = wire()
                        frame.frame, frame.weights[4] = 29, .75
                        publish(frame)
                        self.assertEqual(lib.Initial(kind,None),0)
                        received = data()
                        self.assertEqual(getter(ctypes.byref(received)),0)
                        self.assertEqual((received.frame,received.weights[4]),(29,.75))
                        path = Path(directory)/(name+'.frame')
                        with path.open('r+b') as stream:
                            stream.seek(16)
                            stream.write(struct.pack('<Q',1))
                        self.assertEqual(getter(ctypes.byref(received)),13)
                        self.assertEqual(lib.Release(kind),0)
                        self.assertEqual(lib.Initial(kind,None),1036)
                        for path in Path(directory).glob('*.frame'):
                            path.unlink()
                self.assertEqual(requests.read_text().splitlines(),['sranipal-linux-lip.service']*4)
            finally:
                lib.Release(1)
                lib.Release(3)
                lib.SRanipalLinux_DestroyRuntimeConnection()

    def test_native_context_failure_retry_reuse_and_destroy(self):
        library = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        create = library.CreateRuntimeConnection
        destroy = library.SRanipalLinux_DestroyRuntimeConnection
        service = SimpleNamespace(state=SimpleNamespace(value="starting"))
        host = RuntimeHost(service)
        master, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(destroy)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(master)):
            self.assertEqual(create(), -2)
            self.assertEqual(host.context_count, 0)
            service.state.value = "streaming"
            with ThreadPoolExecutor(max_workers=4) as callers:
                self.assertEqual(list(callers.map(lambda _: create(), range(8))), [0] * 8)
            self.assertEqual(host.context_count, 1)
            self.assertEqual(destroy(), 0)
            self.assertEqual(host.context_count, 0)
            self.assertEqual(destroy(), 0)
            self.assertEqual(create(), 0)
            host.close()
            self.assertEqual(create(), 1036)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=""):
            self.assertEqual(create(), -3)

    def test_native_timeout_probes_alive_and_retries_on_fresh_master(self):
        import socket
        import struct

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)

        def receive(reader):
            size, = struct.unpack(">Q", reader.read(8))
            return reader.read(4), reader.read(size - 4)

        def peer(listener, handle):
            connection, _ = listener.accept()
            with connection, connection.makefile("rb") as reader:
                connection.settimeout(5)
                self.assertEqual(reader.read(8), bytes.fromhex("0053500000300000"))
                connection.sendall(bytes.fromhex("0053500000310000"))
                tag, request = receive(reader)
                handle(connection, reader, tag, request)

        def partial(conn, reader, tag, request):
            self.assertEqual(struct.unpack_from("<H", request, 6)[0], 1)
            if during_module:
                conn.sendall(struct.pack(">Q", 10) + tag + request[4:6] + bytes(4))
                tag, request = receive(reader)
                self.assertEqual(struct.unpack_from("<H", request, 6)[0], 10)
            conn.sendall(struct.pack(">Q", 14 if during_module else 10) + tag[:2])
            self.assertEqual(reader.read(1), b"")

        def accepted(conn, reader, tag, request):
            for command in (1, 2):
                if command == 2:
                    tag, request = receive(reader)
                self.assertEqual(struct.unpack_from("<H", request, 6)[0], command)
                conn.sendall(struct.pack(">Q", 10) + tag + request[4:6] + bytes(4))

        for healthy, during_module in ((True, False), (False, False), (True, True)):
            with self.subTest(healthy=healthy, during_module=during_module), socket.socket() as master, socket.socket() as alive:
                for listener in (master, alive):
                    listener.bind(("127.0.0.1", 0))
                    listener.listen()
                    listener.settimeout(5)

                def probe(conn, reader, tag, request):
                    self.assertEqual(request, b"Are you alive?")
                    conn.sendall(struct.pack(">Q", 5) + bytes(5))
                    if healthy:
                        conn.sendall(struct.pack(">Q", 5) + tag + b"x")

                with ThreadPoolExecutor(max_workers=2) as pool, patch.dict(
                    os.environ, SRANIPAL_LINUX_MASTER_PORT=str(master.getsockname()[1]),
                    SRANIPAL_LINUX_ALIVE_PORT=str(alive.getsockname()[1])
                ):
                    master_work = pool.submit(peer, master, partial)
                    alive_work = pool.submit(peer, alive, probe)
                    if during_module:
                        self.assertEqual(lib.CreateRuntimeConnection(), 0)
                        module = ctypes.c_int32(-17)
                        self.assertEqual(lib.SRanipalLinux_CreateModule(11, ctypes.byref(module)), 1022)
                        self.assertEqual(module.value, -17)
                        self.assertEqual(lib.GetStatus(0, None), -2)
                    else:
                        self.assertEqual(lib.CreateRuntimeConnection(), 1022 if healthy else 1036)
                    master_work.result()
                    alive_work.result()
                    retry = pool.submit(peer, master, accepted)
                    self.assertEqual(lib.CreateRuntimeConnection(), 0)
                    self.assertEqual(lib.SRanipalLinux_DestroyRuntimeConnection(), 0)
                    retry.result()

    def test_initial_registers_before_dispatching_eye_or_lip(self):
        import tempfile
        from sranipal_linux.frames import EyeDataV2, LipWire, publish

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        service = SimpleNamespace(state=SimpleNamespace(value="starting"))
        host = RuntimeHost(service)
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        for module in (0, 2, 3):
            self.addCleanup(lib.Release, module)
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port),
            SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_EYE_ENABLED="0"
        ):
            publish(EyeDataV2())
            self.assertEqual(lib.Initial(0, None), -2)
            self.assertEqual(host.context_count, 0)
            service.state.value = "streaming"
            self.assertEqual(lib.Initial(0, None), 1034)
            self.assertEqual(host.context_count, 1)
            # The eye-only host rejects facial module creation.
            self.assertEqual(lib.Initial(3, None), 1)
            publish(LipWire())
            self.assertEqual(lib.Initial(3, None), 1)
            with patch.dict(os.environ, SRANIPAL_LINUX_EYE_ENABLED="1"):
                frame = EyeDataV2()
                frame.frame_sequence = 123
                publish_hosted_eye(frame)
                self.assertEqual(lib.Initial(2, None), 0)
                output = EyeDataV2()
                self.assertEqual(lib.GetEyeData_v2(ctypes.byref(output)), 0)
                self.assertEqual(output.frame_sequence, 123)
            self.assertEqual(host.context_count, 1)

    def test_context_only_status_and_last_release(self):
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        for kind in (0, 1, 2, 3):
            lib.Release(kind)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port)):
            self.assertEqual(lib.GetStatus(0, None), -2)
            self.assertEqual(lib.CreateRuntimeConnection(), 0)
            self.assertEqual(lib.GetStatus(0, None), 1004)
            status = ctypes.c_int32(-1)
            self.assertEqual(lib.GetStatus(0, ctypes.byref(status)), 1011)
            self.assertEqual(status.value, 0)
            self.assertEqual(lib.Release(2), 0)
            self.assertEqual(lib.GetStatus(0, None), -2)
            self.assertEqual(host.context_count, 1)
            host.service.state.value = "starting"
            # The process-wide API context is already established. Recreating
            # that context does not reinitialize the physical producer.
            self.assertEqual(lib.CreateRuntimeConnection(), 0)
            self.assertEqual(lib.GetStatus(0, None), 1004)
            host.service.state.value = "streaming"
            self.assertEqual(lib.CreateRuntimeConnection(), 0)
            self.assertEqual(lib.GetStatus(0, None), 1004)
            self.assertEqual(lib.SRanipalLinux_DestroyRuntimeConnection(), 0)
            self.assertEqual(lib.GetStatus(0, None), -2)

    def test_compiled_module_lifecycle_and_info(self):
        import struct
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        service = SimpleNamespace(state=SimpleNamespace(value="streaming"))
        host = RuntimeHost(service)
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        module = ctypes.c_int32(-1)
        record = (ctypes.c_ubyte * 20)()
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port)):
            self.assertEqual(lib.CreateRuntimeConnection(), 0)
            self.assertEqual(lib.SRanipalLinux_CreateModule(11, ctypes.byref(module)), 0)
            self.assertEqual(module.value, 0)
            prediction = ctypes.c_int32()
            self.assertEqual(lib.SRanipalLinux_CreateModule(14, ctypes.byref(prediction)), 0)
            self.assertEqual(lib.SRanipalLinux_LinkModules(module, prediction, 1), 1014)
            self.assertEqual(lib.SRanipalLinux_LinkModules(prediction, module, 1), 1014)
            self.assertEqual(lib.SRanipalLinux_ModuleCommand(11, prediction), 0)
            for command, state in ((11, 1), (12, 2), (13, 3), (14, 4)):
                self.assertEqual(lib.SRanipalLinux_ModuleCommand(command, module), 0)
                if command == 11:
                    self.assertEqual(lib.SRanipalLinux_LinkModules(module, prediction, 1), 0)
                self.assertEqual(lib.SRanipalLinux_GetModuleInfo(module, record), 0)
                self.assertEqual(struct.unpack_from("<h", bytes(record), 4)[0], state)
            self.assertEqual(lib.SRanipalLinux_ModuleCommand(15, module), 0)
            self.assertEqual(lib.SRanipalLinux_LinkModules(module, prediction, 1), 1011)
            self.assertEqual(lib.SRanipalLinux_GetModuleInfo(module, record), 1011)
            self.assertEqual(lib.SRanipalLinux_CreateModule(9, ctypes.byref(module)), 1)
            self.assertEqual(module.value, -(1 << 31))

    def test_status_other_selectors_query_handle_zero_in_hosted_mode(self):
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        lib.GetStatus.argtypes = [ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)]
        lib.SRanipalLinux_DestroyRuntimeConnection()
        status = ctypes.c_int32(99)
        selectors = (-2147483648, -1, 2, 3, 9, 65536, 2147483647)
        for selector in selectors:
            self.assertEqual(lib.GetStatus(selector, ctypes.byref(status)), -2)
            self.assertEqual(lib.GetStatus(selector, None), -2)
            self.assertEqual(status.value, 99)
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port)):
            self.assertEqual(lib.CreateRuntimeConnection(), 0)
            camera = ctypes.c_int32(-1)
            self.assertEqual(lib.SRanipalLinux_CreateModule(11, ctypes.byref(camera)), 0)
            self.assertEqual(camera.value, 0)
            context = next(iter(host._contexts))
            with patch.object(context, "get_module_info", wraps=context.get_module_info) as query:
                for selector in selectors:
                    self.assertEqual(lib.GetStatus(selector, None), 1004)
                query.assert_not_called()
                for command, expected in ((11, 1), (12, 2), (13, 1), (15, 0)):
                    self.assertEqual(lib.SRanipalLinux_ModuleCommand(command, camera), 0)
                    for selector in selectors:
                        with self.subTest(command=command, selector=selector):
                            status.value = 99
                            self.assertEqual(lib.GetStatus(selector, ctypes.byref(status)),
                                             1011 if command == 15 else 0)
                            self.assertEqual(status.value, expected)
                            query.assert_called_with(0)

    def test_hosted_status_maps_reply_even_when_peer_reports_error(self):
        import struct
        from sranipal_linux.runtime_protocol import ModuleInfo

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        lib.GetStatus.argtypes = [ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)]
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port)):
            self.assertEqual(lib.Initial(2, None), 0)
            context = next(iter(host._contexts))
            for state, expected in ((-32768, 0), (0, 0), (1, 1), (2, 2), (3, 1), (32767, 0)):
                record = bytearray(20)
                struct.pack_into("<h", record, 4, state)
                for error in (0, 1, 1011, -2):
                    with patch.object(context, "get_module_info", return_value=(error, ModuleInfo(bytes(record)))) as query:
                        for selector in (0, -1, 2, 9):
                            with self.subTest(state=state, error=error, selector=selector):
                                value = ctypes.c_int32(99)
                                self.assertEqual(lib.GetStatus(selector, ctypes.byref(value)), error)
                                self.assertEqual(value.value, expected)
                                query.assert_called_with(0)

    def test_eye_v2_standard_calls_drive_remote_lifecycle(self):
        from sranipal_linux.runtime_protocol import RuntimeRequestHeader
        from sranipal_linux.runtime_server import ContextRequests
        library = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(library.SRanipalLinux_DestroyRuntimeConnection)
        self.addCleanup(library.Release, 2)
        requests = []
        camera_available = [True]
        handle = ContextRequests.handle
        def record(server, packet):
            header = RuntimeRequestHeader.decode(packet[:14])
            requests.append(header.command)
            if header.command == 19 and not camera_available[0]:
                import struct
                self.assertEqual((len(packet), header.field1, header.field2), (15, 14, 0))
                return struct.pack("<Hi?", header.sequence, 0, False)
            return handle(server, packet)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port)), patch.object(ContextRequests, "handle", record):
            # Reject the second create, after the host has allocated the camera.
            host.module_types = {11}
            self.assertEqual(library.Initial(2, None), 1)
            # Rollback attempts Stop for both stored handles. The mock host's
            # allocated camera has not started, so neither cleanup continues.
            self.assertEqual(requests, [1, 10, 19, 10, 13, 13])
            host.module_types = {11, 14}
            requests.clear()
            # The first failure retains the connection and its bound handler.
            camera_available[0] = False
            self.assertEqual(library.Initial(2, None), 1038)
            camera_available[0] = True
            self.assertEqual(requests, [10, 19, 13])
            requests.clear()
            self.assertEqual(library.Initial(2, None), 0)
            self.assertEqual(library.Initial(2, None), 0)
            status = ctypes.c_int32(-1)
            self.assertEqual(library.GetStatus(0, ctypes.byref(status)), 0)
            self.assertEqual(status.value, 2)
            self.assertEqual(library.Release(2), 0)
            self.assertEqual(requests, [10, 19, 10, 11, 11, 12, 12, 16]*2 + [21, 13, 13])
            self.assertEqual(library.GetStatus(0, ctypes.byref(status)), -2)

    def test_wearable_only_host_serves_polling_callbacks_and_preview_capabilities(self):
        from pathlib import Path
        from queue import Queue
        import tempfile
        from sranipal_linux.frames import EyeData, EyeDataV2, publish

        lib = ctypes.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        service = SimpleNamespace(state=SimpleNamespace(value='streaming'),
                                  runtime=SimpleNamespace(association='wearable-only'))
        host = RuntimeHost(service, external_face=True, announce=True)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory,
                SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_EYE_ENABLED='1'):
            master, _ = host.start(0, 0)
            self.addCleanup(host.close)
            self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
            with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(master)):
                # The tracked headset identity is positive while the producer has no predictor.
                frame = EyeDataV2()
                frame.frame_sequence, frame.timestamp = 7, 31
                frame.verbose.left.validity = 15
                frame.verbose.left.openness = .625
                frame.verbose.left.direction.x = -.125
                publish(frame,eye_aux=bytes(frame.verbose))
                self.assertEqual(lib.IsViveProEye(),1)
                self.assertEqual(lib.Initial(0,None),0)
                self.addCleanup(lib.Release,0)
                self.assertEqual(lib.Initial(2,None),0)
                self.addCleanup(lib.Release,2)
                self.assertEqual(host.tracking_status_modules()[0],set())
                legacy, modern = EyeData(), EyeDataV2()
                legacy.no_user = modern.no_user = 1
                modern.left_expression.wide = .75
                for getter,output in ((lib.GetEyeData,legacy),(lib.GetEyeData_v2,modern)):
                    self.assertEqual(getter(ctypes.byref(output)),0)
                    self.assertEqual((output.no_user,output.frame_sequence,output.timestamp),(1,7,31))
                    self.assertEqual(bytes(output.verbose),bytes(frame.verbose))
                pixels = (ctypes.c_ubyte*20000)(*([73]*20000))
                image, expression = ctypes.c_int32(-1),ctypes.c_int32(-1)
                caps = lib.SRanipalLinux_GetEyeFrameCapabilities
                self.assertEqual(caps(ctypes.byref(modern),pixels,20000,ctypes.byref(image),ctypes.byref(expression)),0)
                self.assertEqual((image.value,expression.value,modern.left_expression.wide),(0,0,.75))
                self.assertEqual(bytes(pixels),bytes([73])*20000)
                received = Queue()
                @ctypes.CFUNCTYPE(None, ctypes.POINTER(EyeDataV2))
                def callback(ptr):
                    received.put((ptr.contents.frame_sequence,ptr.contents.verbose.left.openness))
                self.assertEqual(lib.RegisterEyeDataCallback_v2(callback),0)
                try:
                    self.assertEqual(received.get(timeout=1),(7,.625))
                finally:
                    self.assertEqual(lib.UnregisterEyeDataCallback_v2(callback),0)
                Path(directory,'eye.frame').unlink()
                self.assertEqual(lib.GetEyeData_v2(ctypes.byref(modern)),13)
                self.assertEqual(lib.Release(0),0)
                self.assertEqual(lib.Release(2),0)

    def test_negative_headset_identity_starts_only_the_available_eye_camera(self):
        from sranipal_linux.runtime_protocol import RuntimeRequestHeader
        from sranipal_linux.runtime_server import ContextRequests

        import tempfile
        from sranipal_linux.frames import EyeData, EyeDataV2, Verbose, publish
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")), module_types=(11,))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        requests = []
        handle = ContextRequests.handle
        def record(server, packet):
            requests.append(RuntimeRequestHeader.decode(packet[:14]).command)
            return handle(server, packet)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_EYE_ENABLED="1",
                        SRANIPAL_LINUX_HID_NODE="invalid-node"), patch.object(ContextRequests, "handle", record):
            self.assertEqual(lib.IsViveProEye(), 0)
            self.assertEqual(lib.Initial(2, None), 0)
            self.assertEqual(requests, [1, 10, 19, 11, 12])
            requests.clear()
            self.assertEqual(lib.Initial(0, None), 0)
            output = EyeDataV2()
            output.no_user = 1
            output.left_expression.wide = .75
            frame = EyeDataV2()
            frame.frame_sequence, frame.timestamp = 19, 27
            frame.verbose.left.openness = .25
            camera = Verbose()
            camera.left.openness = .5
            publish(frame, eye_aux=bytes(camera) + bytes(20024))
            self.assertEqual(lib.GetEyeData_v2(ctypes.byref(output)), 0)
            self.assertEqual((output.frame_sequence, output.timestamp, output.verbose.left.openness,
                              output.no_user, output.left_expression.wide), (19, 27, .5, 1, .75))
            has_image = ctypes.c_int32(-1)
            pixels = (ctypes.c_ubyte * 20001)()
            pixels[20000] = 0xa5
            publish(frame, eye_aux=bytes(camera) + bytes(24) + bytes([73])*20000)
            combined = lib.SRanipalLinux_GetEyeFrameWithPreview
            self.assertEqual(combined(ctypes.byref(output),pixels,19999,ctypes.byref(has_image)),1)
            self.assertEqual(has_image.value,-1)
            self.assertEqual(combined(ctypes.byref(output),pixels,20000,ctypes.byref(has_image)),0)
            self.assertEqual((has_image.value, output.no_user, output.left_expression.wide,
                              output.verbose.left.openness), (1,1,.75,.5))
            self.assertEqual(bytes(pixels), bytes([73])*20000+b'\xa5')
            publish(frame)
            self.assertEqual(combined(ctypes.byref(output),pixels,20000,ctypes.byref(has_image)),13)
            publish(frame, eye_aux=bytes(camera) + bytes(20024))
            legacy = EyeData()
            legacy.no_user = 1
            self.assertEqual(lib.GetEyeData(ctypes.byref(legacy)), 0)
            self.assertEqual((legacy.verbose.left.openness, legacy.no_user), (.5, 1))
            self.assertEqual(lib.Release(2), 0)
            self.assertEqual(requests, [10, 19, 11, 12, 17, 17, 0x4c53, 0x4c53, 17, 17, 13])
            state = ctypes.c_int32()
            self.assertEqual(lib.GetStatus(0, ctypes.byref(state)), 0)
            self.assertEqual(state.value, 1)
            self.assertEqual(lib.Release(0), 0)
            self.assertEqual(requests, [10, 19, 11, 12, 17, 17, 0x4c53, 0x4c53, 17, 17, 13, 21, 13])
            self.assertEqual(lib.Initial(0, None), 0)
            requests.clear()
            image = (ctypes.c_ubyte * 20000)(*([0xa5] * 20000))
            values = (ctypes.c_float * 6)(*([99.] * 6))
            image_pointer = ctypes.c_void_p(ctypes.addressof(image))
            values_pointer = ctypes.c_void_p(ctypes.addressof(values))
            legacy.frame_sequence = -9
            legacy.timestamp = -10
            legacy.verbose.left.openness = 0.
            self.assertEqual(lib.GetEyeDataAndImage(ctypes.byref(legacy), ctypes.byref(image_pointer),
                                                    ctypes.byref(values_pointer)), 13)
            self.assertEqual((legacy.verbose.left.openness, legacy.no_user, legacy.frame_sequence,
                              legacy.timestamp), (.5, 1, -9, -10))
            self.assertEqual(bytes(image), bytes([0xa5]) * 20000)
            self.assertEqual(list(values), [99.] * 6)
            # AndImage always uses the stored predictor global, even on a
            # non-Pro-Eye headset. Its initial zero aliases this mock camera.
            # The reply cannot fit predictor buffers; the defensive native
            # transport rejects its sizes and retires the connection.
            self.assertEqual(requests, [17, 17])
            self.assertEqual(lib.GetStatus(0, ctypes.byref(state)), -2)

    def test_release_stops_shared_camera_and_keeps_original_status_selector(self):
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        for family, kinds in ((0, (11, 12, 14)), (1, (9, 10, 15))):
            with self.subTest(family=family):
                host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")), module_types=kinds)
                port, _ = host.start(0, 0)
                try:
                    with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_EYE_ENABLED="1"):
                        for first, second in ((family, family+2), (family+2, family)):
                            self.assertEqual(lib.Initial(first, None), 0)
                            self.assertEqual(lib.Initial(second, None), 0)
                            self.assertEqual(lib.Release(first), 0)
                            status = ctypes.c_int32()
                            self.assertEqual(lib.GetStatus(family, ctypes.byref(status)), 0)
                            # Eye status observes the stopped shared camera.
                            # Lip status always observes the legacy predictor,
                            # which remains started when only v2 is released.
                            self.assertEqual(status.value, 1 if family == 0 or first == 1 else 2)
                            self.assertEqual(lib.Release(second), 0)
                            self.assertEqual(lib.GetStatus(family, ctypes.byref(status)), -2)
                finally:
                    lib.SRanipalLinux_DestroyRuntimeConnection()
                    host.close()

    def test_legacy_prediction_bypass_reaches_host_and_sdk_getters(self):
        import tempfile
        from sranipal_linux.eye_runtime import EyeRuntime
        from sranipal_linux.eye_measurements import HtcCallbackSample
        from sranipal_linux.frames import EyeData, EyeDataV2, Verbose
        from test_eye_runtime import Session, packet

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,
                SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_EYE_ENABLED='1'):
            with EyeRuntime(Session(),publish_eye_image=True) as runtime:
                service = SimpleNamespace(state=SimpleNamespace(value='streaming'),runtime=runtime)
                host = RuntimeHost(service)
                port, _ = host.start(0,0)
                try:
                    with patch.dict(os.environ,SRANIPAL_LINUX_MASTER_PORT=str(port)):
                        self.assertEqual(lib.Initial(0,None),0)
                        self.assertEqual(lib.Initial(2,None),0)
                        data, modern, verbose = EyeData(), EyeDataV2(), Verbose()
                        verbose.left.openness, verbose.right.openness = .125, .625
                        def publish(sequence):
                            runtime.consume(packet(0x505,HtcCallbackSample(sequence,31,bytes(verbose))))
                        def read_values():
                            image = (ctypes.c_ubyte*20000)()
                            values = (ctypes.c_float*6)()
                            ip, vp = (ctypes.c_void_p(ctypes.addressof(buf)) for buf in (image,values))
                            self.assertEqual(lib.GetEyeDataAndImage(ctypes.byref(data),ctypes.byref(ip),ctypes.byref(vp)),0)
                            return list(values)
                        publish(1)
                        prior = read_values()
                        self.assertEqual(lib.SRanipalLinux_SetLegacyEyePredictionBypass(1),0)
                        publish(2)
                        self.assertEqual(read_values(),[0.,.125,.625,*prior[3:]])
                        self.assertEqual(lib.GetEyeData(ctypes.byref(data)),0)
                        from sranipal_linux.live_readout import read_live_frame
                        self.assertNotEqual(bytes(read_live_frame('eye-v1').data), bytes(data))
                        self.assertFalse(runtime.prediction_history.legacy_bypass)
                        self.assertEqual((data.no_user,data.verbose.left.openness,data.verbose.right.openness),
                                         (0,.625,prior[3]))
                        self.assertEqual(lib.GetEyeData_v2(ctypes.byref(modern)),0)
                        self.assertEqual(modern.frame_sequence,2)
                        self.assertEqual(lib.SRanipalLinux_SetLegacyEyePredictionBypass(0),0)
                        publish(3)
                        self.assertEqual(lib.GetEyeData_v2(ctypes.byref(modern)),0)
                        self.assertEqual(read_values()[2:4],[modern.verbose.left.openness,modern.verbose.right.openness])
                        self.assertEqual(lib.SRanipalLinux_SetLegacyEyePredictionBypass(1),0)
                        self.assertEqual(lib.Release(0),0)
                        self.assertEqual(lib.Initial(0,None),0)
                        publish(4)
                        self.assertEqual(lib.GetEyeData_v2(ctypes.byref(modern)),0)
                        self.assertEqual(read_values()[:3],[0.,.125,.625])
                        # Release stops the retained predictor. Restarting it
                        # preserves bypass and history until explicitly changed.
                        self.assertEqual(lib.SRanipalLinux_SetLegacyEyePredictionBypass(0),0)
                        previous_right = modern.verbose.right.openness
                        predictor = host._hosted_eye._modules[14]
                        state = bytes(predictor.processor.memory)
                        self.assertEqual(lib.SRanipalLinux_SetEyePredictionBypass_v2(1),0)
                        with patch.object(runtime.pipeline.tracker,'infer',wraps=runtime.pipeline.tracker.infer) as infer:
                            publish(5)
                            self.assertEqual(infer.call_count,1)
                            self.assertEqual(lib.GetEyeData_v2(ctypes.byref(modern)),0)
                            self.assertEqual((modern.no_user,modern.verbose.left.openness,modern.verbose.right.openness),
                                             (0,.625,previous_right))
                            self.assertEqual(bytes(predictor.processor.memory),state)
                            self.assertFalse(runtime.prediction_history.v2_bypass)
                            self.assertEqual(lib.SRanipalLinux_SetLegacyEyePredictionBypass(1),0)
                            publish(6)
                            self.assertEqual(infer.call_count,2)
                            self.assertEqual(read_values()[:3],[0.,.125,.625])
                            self.assertEqual(lib.Release(2),0)
                            self.assertEqual(lib.Initial(2,None),0)
                            publish(7)
                            self.assertEqual(infer.call_count,3)
                            self.assertEqual(lib.GetEyeData_v2(ctypes.byref(modern)),0)
                            self.assertEqual(modern.frame_sequence,7)
                            self.assertEqual(lib.SRanipalLinux_SetEyePredictionBypass_v2(0),0)
                            publish(8)
                            self.assertEqual(infer.call_count,4)
                finally:
                    lib.Release(0)
                    lib.Release(2)
                    lib.SRanipalLinux_DestroyRuntimeConnection()
                    host.close()

    def test_camera_calibration_needed_uses_hosted_measurement(self):
        from test_eye_runtime import Session, packet
        from sranipal_linux.eye_runtime import EyeRuntime
        from sranipal_linux.eye_measurements import HtcCallbackSample
        from sranipal_linux.frames import Verbose

        runtime = EyeRuntime(Session(), association='latest-image', pipeline=object(),
                             publisher=lambda _: None)
        self.addCleanup(runtime.close)
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming"), runtime=runtime))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        self.addCleanup(lib.Release, 2)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_EYE_ENABLED="1"):
            self.assertEqual(lib.Initial(2, None), 0)
            out = ctypes.c_uint8(99)
            self.assertEqual(lib.IsUserNeedCalibration(ctypes.byref(out)), 13)
            self.assertEqual(out.value, 0)
            measurement = Verbose()
            for sequence, (position, expected) in enumerate(((.5, 0), (.9, 1)), start=1):
                measurement.left.pupil_position.y = position
                runtime.consume(packet(0x505, HtcCallbackSample(sequence, sequence, bytes(measurement))))
                self.assertEqual(lib.IsUserNeedCalibration(ctypes.byref(out)), 0)
                self.assertEqual(out.value, expected)

            for position, sdk_error, expected in ((.5, 0, 0), (.8, 13, 0)):
                measurement.right.pupil_position.y = position
                sample = HtcCallbackSample(3, 3, bytes(measurement), source_fields=frozenset((17,)))
                runtime.consume(packet(0x505, sample))
                out.value = 99
                self.assertEqual(lib.IsUserNeedCalibration(ctypes.byref(out)), sdk_error)
                self.assertEqual(out.value, expected)

            status = ctypes.c_int32()
            host.service.state.value = "failed"
            self.assertEqual(lib.GetStatus(0, ctypes.byref(status)), 0)
            self.assertEqual(status.value, 0)
            out.value = 99
            self.assertEqual(lib.IsUserNeedCalibration(ctypes.byref(out)), 1023)
            self.assertEqual(out.value, 0)
            host.service.state.value = "streaming"
            self.assertEqual(lib.GetStatus(0, ctypes.byref(status)), 0)
            self.assertEqual(status.value, 2)

    def test_hosted_lip_getters_require_requested_preview_in_same_publication(self):
        import tempfile
        from sranipal_linux.frames import LipDataV2, LipWire, LipWireV1, publish
        from test_bridge import LegacyLipData

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="running")),
                           ready_state="running", module_types=(9,10,15))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,
                SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_FRAME_DIR=directory):
            for version, wire, result, getter in ((1,LipWireV1(),LegacyLipData(),lib.GetLipData),
                                                  (3,LipWire(),LipDataV2(),lib.GetLipData_v2)):
                with self.subTest(version=version):
                    self.assertEqual(lib.Initial(version,None),0)
                    try:
                        wire.frame = 17
                        publish(wire)
                        self.assertEqual(getter(ctypes.byref(result)),0)
                        self.assertEqual(result.frame,17)
                        pixels = (ctypes.c_ubyte * 320001)()
                        result.image = ctypes.addressof(pixels)
                        wire.frame = 18
                        publish(wire,preview=b'x'*320000)
                        self.assertEqual(getter(ctypes.byref(result)),0)
                        self.assertEqual(result.frame,18)
                        self.assertEqual(bytes(pixels), b'x'*320000+b'\0')
                        wire.frame = 19
                        publish(wire)
                        before = bytes(result)
                        self.assertEqual(getter(ctypes.byref(result)),13)
                        self.assertEqual(bytes(result),before)
                        self.assertEqual(bytes(pixels), b'x'*320000+b'\0')
                        result.image = None
                        self.assertEqual(getter(ctypes.byref(result)),0)
                        self.assertEqual(result.frame,19)
                    finally:
                        lib.Release(version)

    def test_facial_host_status_tracks_local_producer_lifecycle(self):
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        service = SimpleNamespace(state=SimpleNamespace(value="running"))
        host = RuntimeHost(service, ready_state="running", module_types=(9, 15))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port)):
            self.assertEqual(lib.Initial(3, None), 0)
            try:
                status = ctypes.c_int32()
                for state, expected in (("running", 2), ("failed", 0), ("closed", 1)):
                    service.state.value = state
                    self.assertEqual(lib.GetStatus(1, ctypes.byref(status)), 0)
                    self.assertEqual(status.value, expected)
            finally:
                lib.Release(3)

    def test_camera_property_exports_follow_the_client_connection(self):
        import struct
        from sranipal_linux.runtime_server import ContextRequests

        class Parameter(ctypes.Structure):
            _fields_ = [("factor", ctypes.c_double)]

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        lib.GetEyeParameter.argtypes = [ctypes.POINTER(Parameter)]
        lib.SetEyeParameter.argtypes = [Parameter]
        lib.IsUserNeedCalibration.argtypes = [ctypes.POINTER(ctypes.c_uint8)]
        lib.SRanipalLinux_DestroyRuntimeConnection()
        self.assertEqual(lib.GetEyeParameter(None), -2)
        self.assertEqual(lib.IsUserNeedCalibration(None), -2)
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)

        requests = []
        camera = 0
        original = ContextRequests.handle

        def peer(server, packet):
            nonlocal camera
            seq, command, module, prop, kind = struct.unpack_from("<HHhHH", packet, 4)
            if (command, prop, kind) in ((19, 13, 0), (19, 2, 3), (20, 2, 3)):
                requests.append((module, command, prop, packet[14:]))
                return struct.pack("<Hi", seq, reply_status) + reply_value
            response = original(server, packet)
            if command == 10 and module == 11:
                camera, = struct.unpack_from("<i", response, 6)
            return response

        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_EYE_ENABLED="1"), \
                patch.object(ContextRequests, "handle", peer):
            self.assertEqual(lib.CreateRuntimeConnection(), 0)
            for phase in ("created", "initialized", "released"):
                if phase == "initialized":
                    self.assertEqual(lib.Initial(2, None), 0)
                if phase == "released":
                    self.assertEqual(lib.Release(2), 0)
                for reply_status, bits in ((0, struct.pack("<d", 1.5)),
                                           (1011, bytes.fromhex("420000000000f87f"))):
                    reply_value = bits
                    value = Parameter(-1)
                    self.assertEqual(lib.GetEyeParameter(ctypes.byref(value)), reply_status)
                    self.assertEqual(bytes(value), bits)
                    self.assertEqual(requests[-1][:3], (camera, 19, 2))
                reply_status, reply_value = 1023, b"\x01"
                needed = ctypes.c_uint8(99)
                self.assertEqual(lib.IsUserNeedCalibration(ctypes.byref(needed)), 1023)
                self.assertEqual(needed.value, 1)
                self.assertEqual(requests[-1][:3], (camera, 19, 13))
                reply_status, reply_value = 1011, b""
                self.assertEqual(lib.SetEyeParameter(Parameter(-1.5)), 1011)
                self.assertEqual(requests[-1], (camera, 20, 2, struct.pack("<d", -1.5)))

            # A truncated field has no complete value to copy.
            value = Parameter(.75)
            reply_status, reply_value = 13, b""
            self.assertEqual(lib.GetEyeParameter(ctypes.byref(value)), 1036)
            self.assertEqual(value.factor, .75)

    def test_hosted_eye_parameter_controls_only_the_module_filter(self):
        from test_eye_runtime import Session
        from sranipal_linux.eye_runtime import EyeRuntime
        from sranipal_linux.gaze_filter import GazeSmoother

        class EyeParameter(ctypes.Structure):
            _fields_ = [("sensitivity", ctypes.c_double)]

        runtime = EyeRuntime(Session(), association="latest-image", pipeline=object(),
                             publisher=lambda _: None, gaze_smoother=GazeSmoother(),
                             gaze_clock=lambda: 0.0)
        self.addCleanup(runtime.close)
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming"), runtime=runtime))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        self.addCleanup(lib.Release, 2)
        lib.GetEyeParameter.argtypes = [ctypes.POINTER(EyeParameter)]
        lib.SetEyeParameter.argtypes = [EyeParameter]
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_EYE_ENABLED="1"):
            self.assertEqual(lib.Initial(2, None), 0)
            for sensitivity in (0.0, 0.123456789, 1.0):
                self.assertEqual(lib.SetEyeParameter(EyeParameter(sensitivity)), 0)
                self.assertEqual(host._hosted_eye.get_sensitivity(), sensitivity)
                self.assertEqual(runtime.get_gaze_sensitivity(), .007)
                result = EyeParameter(-1)
                self.assertEqual(lib.GetEyeParameter(ctypes.byref(result)), 0)
                self.assertEqual(result.sensitivity, sensitivity)
            for invalid in (-float("inf"), float("inf"), -0.1, 1.1):
                self.assertEqual(lib.SetEyeParameter(EyeParameter(invalid)), 1)
                self.assertEqual(host._hosted_eye.get_sensitivity(), 1.0)
                self.assertEqual(runtime.get_gaze_sensitivity(), .007)
            nan_bytes = bytes.fromhex('420000000000f87f')
            self.assertEqual(lib.SetEyeParameter(EyeParameter.from_buffer_copy(nan_bytes)), 0)
            result = EyeParameter()
            self.assertEqual(lib.GetEyeParameter(ctypes.byref(result)), 0)
            self.assertEqual(bytes(result), nan_bytes)
            self.assertFalse(runtime.gaze_smoother.enabled)
            runtime.close()
            result = EyeParameter(-1)
            self.assertEqual(lib.GetEyeParameter(ctypes.byref(result)), 0)
            self.assertEqual(bytes(result), nan_bytes)

    def test_public_clock_routes_and_copies_complete_module_replies(self):
        import struct
        from sranipal_linux.runtime_server import ContextRequests

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        lib.SRanipal_GetSystemTime.argtypes = [ctypes.POINTER(ctypes.c_int64)]
        lib.SRanipalLinux_DestroyRuntimeConnection()
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        cameras = [0]
        requests = []
        original = ContextRequests.handle

        def peer(server, packet):
            seq, command, module, prop, kind = struct.unpack_from("<HHhHH", packet, 4)
            if (command, prop) == (19, 16):
                requests.append((module, kind, packet[14:]))
                return struct.pack("<Hi", seq, status) + words
            if (command, prop) == (20, 15):
                requests.append((module, kind, packet[14:]))
                return struct.pack("<Hi", seq, status)
            response = original(server, packet)
            if command == 10 and module == 11:
                cameras.append(struct.unpack_from("<i", response, 6)[0])
            return response

        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_EYE_ENABLED="1"), \
                patch.object(ContextRequests, "handle", peer):
            self.assertEqual(lib.CreateRuntimeConnection(), 0)
            for phase in ("connected", "initialized", "released"):
                if phase == "initialized":
                    self.assertEqual(lib.Initial(2, None), 0)
                    self.assertEqual(len(cameras), 2)
                if phase == "released":
                    self.assertEqual(lib.Release(2), 0)
                for status, low, high, expected in ((0, 7, 2, 0x200007),
                                                     (13, 0x100000, 1, 0x100000),
                                                     (1011, -2, 0x123, -2),
                                                     (1023, 35, -16, -16777181)):
                    with self.subTest(phase=phase, status=status):
                        words = struct.pack("<ii", low, high)
                        out = ctypes.c_int64(99)
                        self.assertEqual(lib.SRanipal_GetSystemTime(ctypes.byref(out)), status)
                        self.assertEqual(out.value, expected)
                        self.assertEqual(requests[-1], (cameras[-1], 4, bytes(8)))
                        self.assertEqual(lib.SRanipal_UpdateTimeSync(), status)
                        self.assertEqual(requests[-1], (cameras[-1], 0, b"\x01"))
            words = bytes(4)
            out = ctypes.c_int64(123)
            self.assertEqual(lib.SRanipal_GetSystemTime(ctypes.byref(out)), 1036)
            self.assertEqual(out.value, 123)

    def test_hosted_system_clock_uses_camera_clock_for_both_sdk_versions(self):
        now = [0]
        service = SimpleNamespace(state=SimpleNamespace(value="streaming"), clock_ns=lambda: now[0])
        host = RuntimeHost(service)
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        lib.SRanipal_GetSystemTime.argtypes = [ctypes.POINTER(ctypes.c_int64)]
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_EYE_ENABLED="1"):
            for version in (0, 2):
                with self.subTest(version=version):
                    service.state.value = "streaming"
                    self.assertEqual(lib.Initial(version, None), 0)
                    try:
                        output = ctypes.c_int64(-1)
                        for micros in (0, (1 << 20)-1, 1 << 20, (1 << 40)-1, 1 << 40, (1 << 40)+1):
                            now[0] = micros * 1000 + 999
                            self.assertEqual(lib.SRanipal_GetSystemTime(ctypes.byref(output)), 0)
                            self.assertEqual(output.value, micros % (1 << 40))
                        service.state.value = "closed"
                        self.assertEqual(lib.SRanipal_GetSystemTime(ctypes.byref(output)), 1023)
                        self.assertEqual(output.value, 0)
                    finally:
                        lib.Release(version)

    def test_sdk_accepts_invalid_change_only_during_module_initialization(self):
        import struct
        from sranipal_linux.runtime_protocol import RuntimeRequestHeader
        from sranipal_linux.runtime_server import ContextRequests

        lib = ctypes.CDLL(os.environ["SRANIPAL_TEST_LIBRARY"])
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value="streaming")),
                           module_types=(9, 10, 11, 12, 14, 15))
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        original = ContextRequests.handle
        with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port), SRANIPAL_LINUX_EYE_ENABLED="1"):
            for module in range(4):
                for operation, expected in ((11, 0), (12, 1021)):
                    with self.subTest(module=module, operation=operation):
                        replies = []
                        def respond(requests, packet):
                            header = RuntimeRequestHeader.decode(packet[:14])
                            if header.command == operation:
                                replies.append(header.command)
                                if operation == 11:
                                    # The supplied INVALID_CHANGE represents a
                                    # module that is already initialized. Keep
                                    # the registry state consistent with that.
                                    original(requests, packet)
                                return struct.pack("<Hi", header.sequence, 1021)
                            return original(requests, packet)
                        with patch.object(ContextRequests, 'handle', respond):
                            self.assertEqual(lib.Initial(module, None), expected)
                        self.assertEqual(len(replies), 2 if operation == 11 else 1)
                        self.assertEqual(lib.Release(module), 0)

    def test_facial_start_failure_preserves_active_sdk_modules(self):
        import tempfile
        from sranipal_linux.frames import EyeDataV2, LipWire, LipWireV1, publish

        lib = ctypes.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        host = RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')), external_face=True)
        port, _ = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, SRANIPAL_LINUX_FRAME_DIR=directory, SRANIPAL_LINUX_MASTER_PORT=str(port)):
            self.assertEqual(lib.Initial(2, None), 0)
            for shared in (False, True):
                with self.subTest(shared_camera=shared):
                    publish(LipWireV1())
                    if shared:
                        self.assertEqual(lib.Initial(1, None), 0)
                    publish(LipWire())
                    available = host._module_available
                    checks = []
                    def drop_at_start(kind):
                        if kind == 15:
                            checks.append(kind)
                            return len(checks) == 1
                        return available(kind)
                    with patch.object(host, '_module_available', side_effect=drop_at_start):
                        self.assertEqual(lib.Initial(3, None), 1023)
                    self.assertEqual(len(checks), 2)
                    publish_hosted_eye(EyeDataV2())
                    self.assertEqual(lib.GetEyeData_v2(ctypes.byref(EyeDataV2())), 0)
                    if shared:
                        state = ctypes.c_int32()
                        self.assertEqual(lib.GetStatus(1, ctypes.byref(state)), 0)
                        self.assertEqual(state.value, 2)
                    publish(LipWire())
                    self.assertEqual(lib.Initial(3, None), 0)
                    self.assertEqual(lib.Release(3), 0)
                    if shared:
                        self.assertEqual(lib.Release(1), 0)
            self.assertEqual(lib.Release(2), 0)

    def test_shared_host_supports_eye_and_independent_face_producer(self):
        import tempfile
        from pathlib import Path
        from sranipal_linux.frames import EyeDataV2, LipDataV2, LipWire, LipWireV1, publish

        lib=ctypes.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        host=RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming')),external_face=True)
        port,_=host.start(0,0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        for module in (1,2,3):
            self.addCleanup(lib.Release,module)
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,
                SRANIPAL_LINUX_FRAME_DIR=directory,SRANIPAL_LINUX_MASTER_PORT=str(port)):
            self.assertEqual(lib.Initial(2,None),0)
            self.assertEqual(lib.Initial(3,None),1023)
            # Camera present, but only the legacy facial predictor is supplying data.
            publish(LipWireV1())
            self.assertEqual(lib.Initial(3,None),1023)
            eye=EyeDataV2()
            eye.frame_sequence=17
            publish_hosted_eye(eye)
            got=EyeDataV2()
            # A failed first facial startup cleans its still-zero predictor
            # global. The original SDK sends cleanup to eye camera handle0.
            self.assertEqual(lib.GetEyeData_v2(ctypes.byref(got)),1011)
            self.assertEqual(lib.Initial(2,None),0)
            self.assertEqual(lib.GetEyeData_v2(ctypes.byref(got)),0)
            self.assertEqual(got.frame_sequence,17)
            face=LipWire()
            face.frame=29
            face.weights[4]=.75
            publish(face)
            self.assertEqual(lib.Initial(3,None),0)
            self.assertEqual(lib.Initial(1,None),0)
            # The reference status selector reads the v1 predictor handle.
            (Path(directory)/'lip-v1.frame').unlink()
            state = ctypes.c_int32()
            self.assertEqual(lib.GetStatus(1,ctypes.byref(state)),0)
            self.assertEqual(state.value,0)
            self.assertEqual(lib.GetLipData_v2(ctypes.byref(LipDataV2())),0)
            self.assertEqual(lib.Release(1),0)
            self.assertEqual(lib.GetStatus(1,ctypes.byref(state)),0)
            self.assertEqual(state.value,1)
            lip=LipDataV2()
            self.assertEqual(lib.GetLipData_v2(ctypes.byref(lip)),0)
            self.assertEqual((lip.frame,lip.weights[4]),(29,.75))
            (Path(directory)/'lip.frame').unlink()
            state=ctypes.c_int32()
            self.assertEqual(lib.GetStatus(1,ctypes.byref(state)),0)
            self.assertEqual(state.value,1)
            self.assertEqual(lib.GetStatus(0,ctypes.byref(state)),0)
            self.assertEqual(state.value,2)
            publish(face)
            self.assertEqual(lib.GetStatus(1,ctypes.byref(state)),0)
            self.assertEqual(state.value,1)
            host.service.state.value = 'stopping'
            self.assertEqual(lib.GetStatus(0,ctypes.byref(state)),0)
            self.assertEqual(state.value,1)
            self.assertEqual(lib.GetStatus(1,ctypes.byref(state)),0)
            self.assertEqual(state.value,1)
            self.assertEqual(host.context_count,1)

    def test_native_client_connects_using_fixed_ports_in_runtime_ini(self):
        import tempfile
        from pathlib import Path
        lib = ctypes.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
        host = RuntimeHost(service, announce=False)
        master, alive = host.start(0, 0)
        self.addCleanup(host.close)
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'SRanipalConfig.ini'
            with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory,
                            SRANIPAL_LINUX_RUNTIME_CONFIG=str(path), SRANIPAL_LINUX_AUTOSTART='invalid'):
                os.environ.pop('SRANIPAL_LINUX_MASTER_PORT', None)
                for encoding in ('ascii','utf-8-sig','utf-16','utf-16-be'):
                    content = f'[RuntimeConfig]\r\nPortMaster={master}\r\nPortAlive={alive}\r\n'
                    path.write_bytes((b'\xfe\xff' if encoding=='utf-16-be' else b'') + content.encode(encoding))
                    self.assertEqual(lib.Initial(2,None),0)
                    self.assertEqual(host.context_count,1)
                    self.assertEqual(lib.Release(2),0)
                    self.assertEqual(lib.SRanipalLinux_DestroyRuntimeConnection(),0)
                for invalid in ('', 'PortMaster=0\nPortAlive=3','PortMaster=2\nPortAlive=2',
                                'PortMaster=65536\nPortAlive=1','PortMaster=+2\nPortAlive=1',
                                'PortMaster=2\nPortMaster=3\nPortAlive=1'):
                    path.write_text('[RuntimeConfig]\n'+invalid)
                    self.assertEqual(lib.Initial(2,None),-3)
                os.environ['SRANIPAL_LINUX_MASTER_PORT'] = str(master)
                self.assertEqual(lib.CreateRuntimeConnection(),0)

    def test_facial_driver_selector_propagates_missing_factory_and_controls_capable_peer(self):
        import struct
        from sranipal_linux.runtime_server import ContextRequests
        from sranipal_linux.runtime_protocol import RuntimeRequestHeader
        lib = ctypes.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        for available, enable_status in ((False,0), (True,0), (True,1017)):
            with self.subTest(available=available, enable_status=enable_status):
                service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
                host = RuntimeHost(service, module_types=(13,) if available else (11,12,14))
                port, _ = host.start(0, 0)
                original = ContextRequests.handle
                operations = []
                def handle(requests, packet):
                    header = RuntimeRequestHeader.decode(packet[:14])
                    if header.command in (10,11,12,13,14,15,16,20):
                        operations.append((header.command, struct.unpack_from('<h', packet, 8)[0]))
                    if header.command == 20 and available:
                        module, prop, kind, value = struct.unpack_from('<hhhB', packet, 8)
                        self.assertEqual((module, prop, kind, value), (0,0,0,int(len(operations)==3)))
                        return struct.pack('<Hi', header.sequence, enable_status)
                    return original(requests, packet)
                try:
                    with patch.dict(os.environ, SRANIPAL_LINUX_MASTER_PORT=str(port)), patch.object(ContextRequests,'handle',handle):
                        self.assertEqual(lib.Initial(4,None), enable_status if available else -1)
                        if available and not enable_status:
                            self.assertEqual(lib.Initial(4,None),0)
                            self.assertEqual(lib.Release(2),0)
                        self.assertEqual(lib.Release(4),0)
                        self.assertEqual(lib.Release(4),0)
                        expected = [(10,13)]
                        if available:
                            expected.extend([(11,0),(20,0)])
                            expected.extend([(13,0)] if enable_status else [(13,0),(13,0),(20,0)])
                        self.assertEqual(operations, expected)
                finally:
                    lib.SRanipalLinux_DestroyRuntimeConnection()
                    host.close()
