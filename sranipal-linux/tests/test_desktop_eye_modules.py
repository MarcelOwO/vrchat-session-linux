"""Settings monitor checks against synthetic publications and real loopback SDK requests."""
from contextlib import ExitStack
import ctypes as C
import io
import os
from pathlib import Path
import struct
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sranipal_linux.dashboard_settings import EyeSettings
from sranipal_linux.eye_service_cli import _start_desktop_host
from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.frames import EyeData, EyeDataV2, LipDataV2, LipWire, LipWireV1, Verbose, publish
from sranipal_linux.live_readout import read_live_frame
from sranipal_linux.runtime_host import RuntimeHost
from sranipal_linux.runtime_protocol import ModuleCommand as Command
from test_runtime_global_modules import WireClient


class DesktopEyeMonitorTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.settings = EyeSettings(self.root/'profile.ini')
        self.stack.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_USER_CONFIG=str(self.settings.path),
                                            SRANIPAL_LINUX_FRAME_DIR=str(self.root),
                                            SRANIPAL_LINUX_HID_NODE='frame', SRANIPAL_LINUX_EYE_ENABLED='1'))
        self.service = SimpleNamespace(state=SimpleNamespace(value='streaming'))
        self.settings.update(read_eula=True,accepted=True,enabled=True)

    def make_host(self, *, monitor=True):
        self.host = RuntimeHost(self.service, module_types=(9,10,11,12,14,15),
                                desktop_eye_settings=self.settings if monitor else None)
        master,_ = self.host.start(0,0)
        self.stack.callback(self.host.close)
        self.wire = WireClient(master,303)
        self.stack.callback(self.wire.close)
        self.assertEqual(self.wire.register(),0)
        return master

    def states(self, modules):
        states={}
        for kind,handle in modules.items():
            status,record=self.wire.info(handle)
            self.assertEqual(status,0)
            states[kind]=struct.unpack_from('<h',record,4)[0]
        return states

    def start_camera(self):
        status,handle=self.wire.create(11)
        self.assertEqual(status,0)
        for action in (Command.INITIALIZE,Command.START):
            self.assertEqual(self.wire.command(action,handle),0)
        return handle

    def test_default_monitor_stops_only_existing_modules_and_matches_profile_int(self):
        self.make_host()
        handle=self.start_camera()
        # The executable maps the Win32 profile default value 2 to off, even
        # when 2 was explicitly present. All other nonzero DWORDs count as on.
        for value,stop in (('-1',False),('3',False),('2',True),('0',True),('0x10',False),
                           ('invalid',True),(None,True)):
            with self.subTest(value=value):
                if value is None:
                    self.settings.path.unlink()
                else:
                    self.settings.path.write_text(f'[UserConfig]\nEnableEyeTracking={value}\n')
                self.assertEqual(self.wire.command(Command.START,handle),0)
                self.host._apply_desktop_eye_setting()
                self.assertEqual(self.states({11:handle}),{11:3 if stop else 2})
                self.assertEqual(dict(self.host._module_registry.modules),{11:handle})
        self.assertEqual(self.host._module_registry.owners[handle],{303})

    def test_embedded_host_never_starts_the_desktop_monitor(self):
        with patch.object(RuntimeHost,'_start_desktop_eye_monitor',side_effect=AssertionError('Unexpected desktop role')):
            self.make_host(monitor=False)
            self.assertIsNone(self.host.desktop_eye_enabled_at_start)
            self.start_camera()

    def test_cli_reports_the_first_settings_poll_without_reading_twice(self):
        for value, hint in ((2, True), (3, False)):
            with self.subTest(value=value), ExitStack() as stack:
                settings = Mock()
                settings.read.return_value.enabled = value
                host = RuntimeHost(self.service, desktop_eye_settings=settings)
                stack.callback(host.close)
                output = stack.enter_context(patch('sys.stdout', new_callable=io.StringIO))
                errors = stack.enter_context(patch('sys.stderr', new_callable=io.StringIO))
                _start_desktop_host(host, (0, 0))
                settings.read.assert_called_once_with()
                self.assertEqual('sranipal-linux-dashboard' in errors.getvalue(), hint)
                self.assertEqual(output.getvalue(), '')

    def test_engine_retires_queued_callbacks_on_stop_and_keeps_v2_lifetime(self):
        self.service.runtime=SimpleNamespace(attach_hosted_eye=lambda engine:setattr(self, 'engine', engine))
        self.make_host()
        camera=self.start_camera()
        for kind in (12,14):
            status,predictor=self.wire.create(kind)
            self.assertEqual(status,0)
            self.assertEqual(self.wire.command(Command.INITIALIZE,predictor),0)
            self.assertEqual(self.wire.request(16,camera,predictor,1)[0],0)
            self.assertEqual(self.wire.command(Command.START,predictor),0)

        def feed(sequence):
            sample=HtcCallbackSample(sequence,sequence*8,bytes(Verbose()))
            self.engine.feed(sample,bytes(20000),(.95,.2,.7,.3,.6),sequence=sequence,
                             timestamp_ms=sequence*8,gaze_time=sequence*.008,published_ns=time.monotonic_ns())

        callbacks={kind:self.engine.callback_publications(kind) for kind in (11,12,14)}
        readers={kind:self.stack.enter_context(source.subscribe()) for kind,source in callbacks.items()}
        feed(1)
        generations={kind:read(0)[0] for kind,read in readers.items()}
        feed(2)
        self.settings.update(enabled=False)
        self.host._apply_desktop_eye_setting()
        feed(3)
        for kind in (11,12):
            self.assertFalse(callbacks[kind].is_current(generations[kind]))
            self.assertIsNone(readers[kind](0))
        self.assertTrue(callbacks[14].is_current(generations[14]))
        self.assertIsNotNone(readers[14](0))  # V2 retains the publication from before camera stop.
        self.assertIsNone(readers[14](0))

    @unittest.skipUnless(os.getenv('SRANIPAL_TEST_LIBRARY'),'Build the native SDK')
    def test_periodic_profile_stop_preserves_owners_direct_frames_facial_and_v2_predictor(self):
        master=self.make_host()
        self.stack.enter_context(patch.dict(os.environ,SRANIPAL_LINUX_MASTER_PORT=str(master)))
        sdk=C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        sdk.SRanipalLinux_DestroyRuntimeConnection()
        self.stack.callback(sdk.SRanipalLinux_DestroyRuntimeConnection)

        def publish_frames(sequence):
            frame=EyeDataV2(frame_sequence=sequence,timestamp=67)
            aux=bytes(frame.verbose)+struct.pack('<6f',*range(6))+bytes(20000)+bytes(120)
            publish(frame,eye_aux=aux)
            publish(LipWire(frame=sequence,time=67),preview=bytes(320000))
            publish(LipWireV1(frame=sequence,time=67),preview=bytes(320000))

        publish_frames(41)
        for selector in (0,1,2,3):
            self.assertEqual(sdk.Initial(selector,None),0)
            self.stack.callback(sdk.Release,selector)
        modules=dict(self.host._module_registry.modules)
        self.assertEqual(set(modules),{9,10,11,12,14,15})
        self.assertEqual(self.wire.command(Command.START,modules[11]),0)
        self.assertEqual(self.wire.command(Command.START,modules[12]),0)
        registry=self.host._module_registry
        owners={kind:set(registry.owners[handle]) for kind,handle in modules.items()}
        self.assertEqual(owners[11],{303,os.getpid()})
        self.assertEqual(owners[12],{303,os.getpid()})
        before=self.states(modules)
        self.assertEqual(before,{kind:2 for kind in modules})
        eye=EyeData()
        self.assertEqual(sdk.GetEyeData(C.byref(eye)),0)
        self.assertEqual(eye.frame_sequence,41)

        self.settings.update(enabled=False)
        # Observe a worker tick using the production two-second interval.
        deadline=time.monotonic()+4
        while self.states(modules)[11]!=3 and time.monotonic()<deadline:
            time.sleep(.02)
        stopped={kind:3 if kind in (11,12) else 2 for kind in modules}
        self.assertEqual(self.states(modules),stopped)
        self.assertEqual({kind:set(registry.owners[h]) for kind,h in modules.items()},owners)
        publish_frames(42)
        self.assertNotEqual(sdk.GetEyeData(C.byref(eye)),0)
        self.assertNotEqual(sdk.GetEyeData_v2(C.byref(EyeDataV2())),0)  # Also requires shared camera 11.
        self.assertEqual(eye.frame_sequence,41)
        self.assertEqual(read_live_frame('eye').data.frame_sequence,42)
        lip=LipDataV2()
        self.assertEqual(sdk.GetLipData_v2(C.byref(lip)),0)
        self.assertEqual(lip.frame,42)
        self.settings.update(enabled=True)
        self.host._apply_desktop_eye_setting()
        self.assertEqual(self.states(modules),stopped)
        for kind in (11,12):
            self.assertEqual(self.wire.command(Command.START,modules[kind]),0)
        publish_frames(43)
        self.assertEqual(sdk.GetEyeData(C.byref(eye)),0)
        self.assertEqual(eye.frame_sequence,43)
