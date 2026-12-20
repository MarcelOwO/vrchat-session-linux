"""Rust eye migration: numerical histories, C boundary and real runtime paths."""
import ctypes as C
import os
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from sranipal_linux.eye_measurements import HtcCallbackSample
from sranipal_linux.eye_pipeline import EyePipeline
from sranipal_linux.eye_postprocess import EyePostprocessor, EyePostprocessorV1, initialize_eye_state
from sranipal_linux.eye_runtime import EyeRuntime
from sranipal_linux.eye_tracker import EyeTracker
from sranipal_linux.frames import Verbose
from sranipal_linux.hosted_eye import HostedEyeModules
from sranipal_linux.runtime_protocol import ModuleCommand as Command
from sranipal_linux.rust_eye import RustEyePostprocessor, default_library


def sample(index):
    verbose = Verbose()
    verbose.left.validity = 9 if index % 4 else 8
    verbose.right.validity = 9 if index % 3 else 8
    verbose.left.openness, verbose.right.openness = .25, .75
    return HtcCallbackSample(index, index*8, bytes(verbose))


@unittest.skipUnless(default_library().is_file(), 'Build the Rust numerical library to test its backend')
class RustEyeTests(unittest.TestCase):
    def test_backend_rejected_before_host_modules_or_model_loading(self):
        for constructor in (HostedEyeModules, EyeTracker):
            with patch.dict(os.environ, SRANIPAL_LINUX_EYE_NUMERICS='invalid'):
                with self.assertRaises(ValueError): constructor()
            with patch.dict(os.environ, SRANIPAL_LINUX_EYE_NUMERICS='rust',
                            SRANIPAL_LINUX_RUST_LIBRARY='/no-such-eye-library.so'):
                with self.assertRaises(OSError): constructor()

    def test_initializer_preserves_exact_unwritten_fields_and_canaries(self):
        lib = RustEyePostprocessor()._library
        for pattern in (0, 0xa5, 0x5a, 0xff):
            memory = (C.c_ubyte * 866)(*([pattern]*866))
            expected = initialize_eye_state(bytearray([pattern]*864))
            self.assertEqual(lib.srl_eye_initialize(C.byref(memory,1),864),0)
            self.assertEqual(bytes(memory[1:-1]),expected)
            self.assertEqual((memory[0],memory[-1]),(pattern,pattern))
            before=bytes(memory)
            for pointer, count in ((None,864),(C.byref(memory,1),863)):
                self.assertEqual(lib.srl_eye_initialize(pointer,count),1)
                self.assertEqual(bytes(memory),before)

    def test_all_state_bytes_and_outputs_match_through_transitions_and_overflow(self):
        rng = np.random.default_rng(20261120)
        for version, cls in ((1,EyePostprocessorV1),(2,EyePostprocessor)):
            py, rust = cls(), RustEyePostprocessor(version)
            self.assertEqual(py.memory,rust.memory)
            for index in range(2400):
                raw=rng.uniform(0,1.2,5).astype(np.float32)
                if index<400: raw[:]=[1,.8,.8,.2,.3]
                elif index<800: raw[:3]=[1,.001,.001]
                elif index<1000: raw[:]=0
                elif 1200<=index<1250:
                    raw[0]=np.nextafter(np.float32(.05),np.float32(0)) if index%2 else np.float32(.05)
                flags=dict(left_origin_valid=index%4 in (1,3),right_origin_valid=index%4 in (2,3))
                if index==1500:
                    for o in (4,8,0xc,0x10,0x14,0x18,0x1c,0x20,0x24,0x70,0x74,0x78,0x7c):
                        for p in (py,rust): struct.pack_into('<i',p.memory,o,2**31-1)
                a,b=py.step(raw,**flags),rust.step(raw,**flags)
                self.assertEqual(a.tobytes(),b.tobytes(),(version,index))
                self.assertEqual(py.memory,rust.memory,(version,index))

    def test_invalid_inputs_and_flags_keep_history(self):
        for version in (1,2):
            p=RustEyePostprocessor(version)
            for _ in range(220): p.step([1,.5,.6,.3,.4],left_origin_valid=True,right_origin_valid=True)
            before=bytes(p.memory)
            for raw in ([1]*4,[float('nan')]*5,[float('inf')]*5,[-.1]*5):
                with self.assertRaises(ValueError): p.step(raw,left_origin_valid=True,right_origin_valid=True)
                self.assertEqual(bytes(p.memory),before)
            for flag in (0,1,None,np.bool_(True)):
                with self.assertRaises(ValueError): p.step([1]*5,left_origin_valid=flag,right_origin_valid=True)
                self.assertEqual(bytes(p.memory),before)

    def test_c_boundary_checks_and_raw_aliases(self):
        for version in (1,2):
            n=6 if version==1 else 30
            lib=RustEyePostprocessor(version)._library
            memory=(C.c_ubyte*868)(*([0xa5]*868))
            state=C.byref(memory,4)
            # Fresh state, with aligned padding to test overlapping pointers.
            C.memset(state,0,864)
            self.assertEqual(lib.srl_eye_initialize(state,864),0)
            output=(C.c_float*(n+2))(*([99.]*(n+2)))
            values=C.byref(output,4)
            raw=(C.c_float*5)(1,.5,.6,.3,.4)
            before=bytes(memory),bytes(output)
            good=(version,state,864,raw,5,1,1,values,n)
            for field,value in ((0,3),(1,None),(2,863),(3,None),(4,4),(5,2),(6,255),
                                (7,None),(8,n-1),(3,C.byref(raw,1)),
                                (7,C.byref(output,1)),(7,C.byref(memory,4))):
                args=list(good);args[field]=value
                self.assertEqual(lib.srl_eye_step(*args),1)
                self.assertEqual((bytes(memory),bytes(output)),before)
            raw[0]=float('nan')
            self.assertEqual(lib.srl_eye_step(*good),2)
            self.assertEqual((bytes(memory),bytes(output)),before)
            raw[0]=1
            # Raw can alias the output: it is fully copied before any commit.
            for i,value in enumerate(raw): output[i+1]=value
            self.assertEqual(lib.srl_eye_step(version,state,864,values,5,1,1,values,n),0)
            self.assertEqual((output[0],output[-1]),(99.,99.))
            self.assertEqual(bytes(memory[:4]),b'\xa5'*4)

    def test_hosted_versions_keep_independent_histories_and_reset_on_initial(self):
        with patch.dict(os.environ,SRANIPAL_LINUX_EYE_NUMERICS='rust'): engine=HostedEyeModules()
        for kind,handle in ((11,0),(12,1),(14,2)):
            engine.create(kind,handle)
            engine.command(Command.INITIALIZE,kind,handle,0,1)
            engine.command(Command.START,kind,handle,1,2)
        for handle in (1,2):engine.link(0,handle,True)
        references={12:EyePostprocessorV1(),14:EyePostprocessor()}
        for index in range(1,261):
            raw=np.array([1,.5,.7,.4,.2],dtype=np.float32)
            measurement=sample(index)
            engine.feed(measurement,bytes(20000),raw,sequence=index,timestamp_ms=index*8,
                        gaze_time=index*.008,published_ns=index)
            flags=dict(left_origin_valid=bool(measurement.verbose.left.validity&1),
                       right_origin_valid=bool(measurement.verbose.right.validity&1))
            for kind,ref in references.items():
                self.assertEqual(engine.read(kind).fields[0],ref.step(raw,**flags).tobytes())
                self.assertEqual(engine._modules[kind].processor.memory,ref.memory)
                self.assertIsInstance(engine._modules[kind].processor,RustEyePostprocessor)
        legacy=bytes(engine._modules[12].processor.memory)
        engine.command(Command.STOP,14,2,2,3)
        engine.command(Command.RELEASE,14,2,3,4)
        engine.command(Command.INITIALIZE,14,2,4,1)
        self.assertEqual(engine._modules[14].processor.memory,EyePostprocessor().memory)
        self.assertEqual(bytes(engine._modules[12].processor.memory),legacy)

    def test_image_sdk_projection_and_failure_rollback(self):
        pipelines=[]
        for backend in ('python','rust'):
            with patch.dict(os.environ,SRANIPAL_LINUX_EYE_NUMERICS=backend): pipelines.append(EyePipeline())
        self.assertIsInstance(pipelines[1].tracker.postprocessor,RustEyePostprocessor)
        image=np.arange(20000,dtype=np.uint32).astype(np.uint8).reshape(100,200)
        for index in range(60):
            results=[p.process_with_result(image,sample(index),frame_sequence=index,timestamp_ms=index*8)
                     for p in pipelines]
            self.assertEqual(bytes(results[0][0]),bytes(results[1][0]))
            self.assertEqual(results[0][1],results[1][1])
            self.assertEqual(pipelines[0].tracker.postprocessor.memory,pipelines[1].tracker.postprocessor.memory)
        p=pipelines[1]; before=bytes(p.tracker.postprocessor.memory),p._last_outputs
        with patch('sranipal_linux.eye_pipeline.project_expressions',side_effect=RuntimeError('projection failed')):
            with self.assertRaisesRegex(RuntimeError,'projection failed'):
                p.process_with_result(image,sample(61),frame_sequence=61,timestamp_ms=488)
        self.assertEqual((bytes(p.tracker.postprocessor.memory),p._last_outputs),before)

    def test_continuous_divergent_bypass_histories_use_selected_backend(self):
        runtimes=[]; results=[[],[]]
        for i,backend in enumerate(('python','rust')):
            with patch.dict(os.environ,SRANIPAL_LINUX_EYE_NUMERICS=backend):
                pipeline=EyePipeline()
            pipeline.tracker.infer=lambda _:np.array([1,.5,.6,.3,.4],dtype=np.float32)
            def publish(frame, *, eye_aux, rows=results[i]): rows.append((bytes(frame),eye_aux))
            session=SimpleNamespace(close=lambda:None,decode_timed_htc_sample=lambda packet:packet.value)
            runtime=EyeRuntime(session,pipeline=pipeline,publish_eye_image=True,publisher=publish)
            self.addCleanup(runtime.close); runtimes.append(runtime)
        for index in range(260):
            for runtime in runtimes:
                runtime.set_prediction_bypass(12,40<=index<70)
                runtime.set_prediction_bypass(14,120<=index<150)
                runtime.consume(SimpleNamespace(message=SimpleNamespace(opcode=0x505),value=sample(index)))
            self.assertEqual(results[0][-1],results[1][-1])
            self.assertEqual(runtimes[0].prediction_history.legacy_memory,runtimes[1].prediction_history.legacy_memory)
            self.assertEqual(runtimes[0].pipeline.tracker.postprocessor.memory,runtimes[1].pipeline.tracker.postprocessor.memory)
