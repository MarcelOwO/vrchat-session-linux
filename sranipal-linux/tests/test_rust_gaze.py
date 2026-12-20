"""Rust gaze migration: byte-preserving SDK mapping, histories and integration."""
from copy import deepcopy
import ctypes as C
from itertools import count
import math
import os
import random
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.frames import Verbose
from sranipal_linux.gaze_filter import GazeSensitivity, GazeSmoother
from sranipal_linux.gaze_numerics import create_gaze_smoother
from sranipal_linux.hosted_eye import HostedEyeModules
from sranipal_linux.runtime_protocol import ModuleCommand as Command
from sranipal_linux.rust_gaze import RustGazeSmoother, STATE_BYTES, encode_state, default_library


def vectors(verbose):
    return (verbose.combined.eye.origin_mm,verbose.combined.eye.direction,
            verbose.left.origin_mm,verbose.left.direction,verbose.right.origin_mm,verbose.right.direction)


@unittest.skipUnless(default_library().is_file(), 'Build the Rust numerical library to test its backend')
class RustGazeTests(unittest.TestCase):
    def test_selection_fails_before_host_registry_or_device_open(self):
        from test_eye_service_cli import CliTests
        from sranipal_linux.eye_service_cli import _run_once
        for env,error in (({'SRANIPAL_LINUX_GAZE_NUMERICS':'unknown'},ValueError),
                          ({'SRANIPAL_LINUX_GAZE_NUMERICS':'rust',
                            'SRANIPAL_LINUX_RUST_LIBRARY':'/missing-gaze-library.so'},OSError)):
            with patch.dict(os.environ,env):
                with self.assertRaises(error):HostedEyeModules()
                device=Mock(side_effect=AssertionError('device opened'))
                with self.assertRaises(error):
                    _run_once(CliTests().args(),transport_factory=device,pipeline_factory=object,
                              gaze_setting=GazeSensitivity())
                device.assert_not_called()

    def test_complete_sdk_records_and_all_state_fields_match_through_settings(self):
        py,rust=GazeSmoother(),RustGazeSmoother()
        rng=random.Random(72);ticks=0
        nan=struct.unpack('<d',bytes.fromhex('420000000000f87f'))[0]
        factors={10:.007,150:.4,300:1.,400:nan,500:-0.,650:math.nextafter(1.,0.),800:.4}
        for index in range(1000):
            if index in factors:
                for p in (py,rust):p.set_sensitivity(factors[index])
            ticks+=rng.choice((0,1,8,16,100))
            sample=Verbose.from_buffer_copy(rng.randbytes(200))
            for v in vectors(sample):v.x,v.y,v.z=(rng.uniform(-10,10) for _ in range(3))
            a,b=py.apply(sample,ticks/1000),rust.apply(sample,ticks/1000)
            self.assertEqual(bytes(a),bytes(b),index)
            self.assertEqual(encode_state(py),encode_state(rust),index)
            self.assertEqual(struct.pack('<d',py.sensitivity),struct.pack('<d',rust.sensitivity))
        # Original bank order differs from the public Python filter-list order.
        bank=encode_state(rust)
        self.assertEqual(struct.unpack_from('<d',bank,8+48)[0],sample.combined.eye.direction.x)
        self.assertEqual(struct.unpack_from('<d',bank,8+3*88+48)[0],sample.combined.eye.origin_mm.x)

    def test_shared_factor_independent_histories_and_deepcopy_rollback(self):
        setting=GazeSensitivity();first=RustGazeSmoother(setting)
        first.set_sensitivity(.375);sample=Verbose();first.apply(sample,1.)
        checkpoint=deepcopy(first.filters)
        second=RustGazeSmoother(setting)
        self.assertFalse(second.enabled)
        self.assertTrue(all(f.beta==.375 and not f.signal.initialized for f in second.filters))
        second.set_sensitivity(.5)
        self.assertEqual(first.sensitivity,.5)
        self.assertTrue(all(f.beta==.375 and f.signal.initialized for f in first.filters))
        before=encode_state(first)
        sample.left.direction.x=10.;first.apply(sample,2.)
        first.filters=checkpoint
        self.assertEqual(encode_state(first),before)
        second.set_sensitivity(struct.unpack('<d',bytes.fromhex('070000000000f8ff'))[0])
        third=RustGazeSmoother(setting)
        py=GazeSmoother(GazeSensitivity(setting.value))
        for tick in (0.,.01,.02):
            self.assertEqual(bytes(third.apply(sample,tick)),bytes(py.apply(sample,tick)))
            self.assertEqual(encode_state(third),encode_state(py))
        third.set_sensitivity(.5)
        self.assertTrue(all(not f.signal.initialized for f in third.filters))

    def test_invalid_last_vector_time_and_setting_do_not_advance_history(self):
        smoother=RustGazeSmoother();smoother.set_sensitivity(.3)
        sample=Verbose();smoother.apply(sample,1.)
        before=encode_state(smoother),smoother.sensitivity
        sample.right.direction.z=float('nan')
        with self.assertRaises(ValueError):smoother.apply(sample,2.)
        sample.right.direction.z=0
        for timestamp in (True,-1.,0.,float('nan'),float('inf')):
            with self.assertRaises(ValueError):smoother.apply(sample,timestamp)
        for factor in (True,-.1,1.1,float('inf'),-float('inf'),'0.3'):
            with self.assertRaises(ValueError):smoother.set_sensitivity(factor)
        with self.assertRaises(TypeError):smoother.apply(bytes(200),2.)
        self.assertEqual((encode_state(smoother),smoother.sensitivity),before)

    def test_c_boundary_canaries_invalid_arguments_inplace_input_and_atomic_rejection(self):
        lib=RustGazeSmoother()._library
        memory=(C.c_ubyte*(STATE_BYTES+2))(*([0xa5]*(STATE_BYTES+2)))
        state=C.byref(memory,1)
        sample=Verbose();sample.combined.eye.origin_mm.x=1
        output=(C.c_ubyte*202)(*([0x5a]*202));destination=C.byref(output,1)
        self.assertEqual(lib.srl_gaze_initialize(state,STATE_BYTES,.007),0)
        before=bytes(memory),bytes(output)
        args=(state,STATE_BYTES,C.byref(sample),200,1.,destination,200)
        for field,value in ((0,None),(1,STATE_BYTES-1),(2,None),(3,199),(5,None),(6,199),(5,state)):
            bad=list(args);bad[field]=value
            self.assertEqual(lib.srl_gaze_apply(*bad),1)
            self.assertEqual((bytes(memory),bytes(output)),before)
        for value in (-.1,1.1,float('inf')):
            self.assertEqual(lib.srl_gaze_initialize(state,STATE_BYTES,value),2)
            self.assertEqual(lib.srl_gaze_set_sensitivity(state,STATE_BYTES,value),2)
            self.assertEqual((bytes(memory),bytes(output)),before)
        sample.right.direction.z=float('nan')
        self.assertEqual(lib.srl_gaze_apply(*args),2)
        self.assertEqual((bytes(memory),bytes(output)),before)
        sample.right.direction.z=0
        C.memmove(destination,C.byref(sample),200)
        self.assertEqual(lib.srl_gaze_apply(state,STATE_BYTES,destination,200,1.,destination,200),0)
        self.assertEqual(bytes(output[1:-1]),bytes(sample))
        self.assertEqual((memory[0],memory[-1],output[0],output[-1]),(0xa5,0xa5,0x5a,0x5a))
        # A source reset retains undefined padding; bypass retains the whole bank.
        for index in range(18):memory[1+8+index*88+57]=0x73
        self.assertEqual(lib.srl_gaze_set_sensitivity(state,STATE_BYTES,.2),0)
        self.assertTrue(all(memory[1+8+i*88+57]==0x73 for i in range(18)))
        old=bytes(memory)
        self.assertEqual(lib.srl_gaze_set_sensitivity(state,STATE_BYTES,1.),0)
        self.assertEqual(bytes(memory[2:]),old[2:])

    def test_hosted_camera_uses_rust_and_recovers_history_after_failed_publication(self):
        with patch.dict(os.environ,SRANIPAL_LINUX_GAZE_NUMERICS='rust'):engine=HostedEyeModules()
        engine.create(11,0)
        engine.command(Command.INITIALIZE,11,0,0,1);engine.command(Command.START,11,0,1,2)
        smoother=engine._modules[11].smoother
        self.assertIsInstance(smoother,RustGazeSmoother)
        engine.set_sensitivity(.2)
        v=Verbose();v.left.validity=3;v.left.direction.z=1
        def feed(index):
            engine.feed(HtcCallbackSample(index,index,bytes(v)),None,None,sequence=index,
                        timestamp_ms=index,gaze_time=index*.01,published_ns=index)
        feed(1);before=encode_state(smoother);snapshot=engine.read(11)
        v.left.direction.x=1
        with patch.object(engine,'_snapshot',side_effect=RuntimeError('publication failed')):
            with self.assertRaisesRegex(RuntimeError,'publication failed'):feed(2)
        self.assertEqual(encode_state(smoother),before);self.assertIs(engine.read(11),snapshot)
        feed(3)
        self.assertTrue(0<Verbose.from_buffer_copy(engine.read(11).fields[3]).left.direction.x<1)
        retained=encode_state(smoother)
        engine.command(Command.STOP,11,0,2,3);engine.command(Command.RELEASE,11,0,3,4)
        engine.command(Command.INITIALIZE,11,0,4,1)
        self.assertEqual(encode_state(smoother),retained)

    def test_cli_uses_selected_gaze_backend_before_continuous_stream(self):
        from test_eye_service_cli import CliTests,Transport,Link,Session,Service
        from sranipal_linux.eye_service_cli import _run_once
        ticks=count()
        with patch.dict(os.environ,SRANIPAL_LINUX_GAZE_NUMERICS='rust'):
            result=_run_once(CliTests().args(),transport_factory=Transport,pipeline_factory=object,
                link_factory=Link,session_factory=Session,service_factory=Service,
                clock=lambda:next(ticks)*.05,gaze_setting=GazeSensitivity())
        self.assertEqual(result,0)
        self.assertIsInstance(Service.instance.options['gaze_smoother'],RustGazeSmoother)
        self.assertIn('stop',Service.instance.calls)

    @unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'Native SDK library not selected')
    def test_native_sdk_sensitivity_controls_rust_hosted_camera(self):
        from types import SimpleNamespace
        from sranipal_linux.eye_runtime import EyeRuntime
        from sranipal_linux.runtime_host import RuntimeHost
        class Parameter(C.Structure):_fields_=[('sensitivity',C.c_double)]
        with patch.dict(os.environ,SRANIPAL_LINUX_GAZE_NUMERICS='rust'):
            runtime=EyeRuntime(SimpleNamespace(close=lambda:None),association='latest-image',
                pipeline=object(),publisher=lambda _:None,gaze_smoother=create_gaze_smoother(),gaze_clock=lambda:0.)
            self.addCleanup(runtime.close)
            host=RuntimeHost(SimpleNamespace(state=SimpleNamespace(value='streaming'),runtime=runtime))
        port,_=host.start(0,0);self.addCleanup(host.close)
        lib=C.CDLL(os.environ['SRANIPAL_TEST_LIBRARY'])
        self.addCleanup(lib.SRanipalLinux_DestroyRuntimeConnection)
        lib.SetEyeParameter.argtypes=[Parameter];lib.GetEyeParameter.argtypes=[C.POINTER(Parameter)]
        with tempfile.TemporaryDirectory() as directory,patch.dict(os.environ,
                SRANIPAL_LINUX_MASTER_PORT=str(port),SRANIPAL_LINUX_EYE_ENABLED='1',SRANIPAL_LINUX_FRAME_DIR=directory):
            self.assertEqual(lib.Initial(2,None),0)
            try:
                smoother=host._hosted_eye._modules[11].smoother
                self.assertIsInstance(smoother,RustGazeSmoother)
                for value in (.2,.2,1.,-0.):
                    self.assertEqual(lib.SetEyeParameter(Parameter(value)),0)
                    actual=Parameter();self.assertEqual(lib.GetEyeParameter(C.byref(actual)),0)
                    self.assertEqual(bytes(actual),bytes(Parameter(value)))
                    self.assertEqual(smoother.enabled,value<1)
                    self.assertEqual(runtime.get_gaze_sensitivity(),.007)
                payload=bytes.fromhex('420000000000f87f')
                self.assertEqual(lib.SetEyeParameter(Parameter.from_buffer_copy(payload)),0)
                actual=Parameter();self.assertEqual(lib.GetEyeParameter(C.byref(actual)),0)
                self.assertEqual(bytes(actual),payload);self.assertFalse(smoother.enabled)
                for value in (-.1,1.1,float('inf')):self.assertEqual(lib.SetEyeParameter(Parameter(value)),1)
                actual=Parameter();self.assertEqual(lib.GetEyeParameter(C.byref(actual)),0)
                self.assertEqual(bytes(actual),payload)
            finally:lib.Release(2)
