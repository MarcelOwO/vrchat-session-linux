"""Rust migration: byte-exact references, FFI validation and runtime selection."""
import ctypes as C
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

from sranipal_linux.hosted_facial import HostedFacialModules
from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1
from sranipal_linux.lip_tracker import LipTracker, LipTrackerV1, LipTrackerDual
from sranipal_linux.rust_lip import RustLipPostprocessor, default_library
from sranipal_linux.runtime_protocol import ModuleCommand as Command


@unittest.skipUnless(default_library().is_file(), 'Build the Rust numerical library to test its backend')
class RustLipTests(unittest.TestCase):
    def test_missing_or_invalid_backend_fails_before_hosted_module_creation(self):
        with patch.dict(os.environ,SRANIPAL_LINUX_LIP_NUMERICS='unrecognized'):
            with self.assertRaises(ValueError):HostedFacialModules()
        with patch.dict(os.environ,SRANIPAL_LINUX_LIP_NUMERICS='rust',
                        SRANIPAL_LINUX_RUST_LIBRARY='/no-such-sranipal-library.so'):
            with self.assertRaises(OSError):HostedFacialModules()

    def test_outputs_full_state_private_slot_and_counter_boundaries_match(self):
        rng = np.random.default_rng(20261120)
        for version, cls in ((1,LipPostprocessorV1),(2,LipPostprocessor)):
            with self.subTest(version=version):
                py, rust = cls(), RustLipPostprocessor(version)
                self.assertEqual(py.memory, rust.memory)
                for index in range(1200):
                    raw = rng.uniform(0,1.5,30).astype(np.float32)
                    raw[0] = .1 if index%400 > 320 else .9
                    if index in (20,450):
                        for processor in (py,rust):
                            processor.seti(0x114, 2**31-1)
                    if index == 700:
                        raw[0] = np.nextafter(np.float32(.4),np.float32(0))
                    self.assertEqual(py.step(raw).tobytes(),rust.step(raw).tobytes(), (version,index))
                    self.assertEqual(py.memory,rust.memory,(version,index))
                    self.assertEqual(py.output.tobytes(),rust.output.tobytes(),(version,index))

    def test_rejected_inputs_do_not_change_any_state_or_output(self):
        for version in (1,2):
            processor=RustLipPostprocessor(version)
            for _ in range(180):processor.step([.8]*30)
            saved=bytes(processor.memory),processor.output.tobytes()
            for raw in ([.4]*29,[float('nan')]*30,[float('inf')]*30,[-.1]*30):
                with self.assertRaises(ValueError):processor.step(raw)
                self.assertEqual((bytes(processor.memory),processor.output.tobytes()),saved)

    def test_ffi_lengths_nulls_alignment_and_overlap_preserve_canaries(self):
        processor=RustLipPostprocessor(2)
        lib=processor._library
        memory=(C.c_ubyte*786)(*([0xa5]*786))
        raw=(C.c_float*30)(*([.9]*30))
        output=(C.c_ubyte*244)(*([0x5a]*244))
        state=C.byref(memory,1)
        values=C.cast(C.byref(output,4),C.c_void_p)
        self.assertEqual(lib.srl_lip_initialize(2,state,784),0)
        before=bytes(memory),bytes(output)
        for args in ((2,None,784,raw,30,values,60),
                     (3,state,784,raw,30,values,60),
                     (2,state,783,raw,30,values,60),
                     (2,state,784,raw,29,values,60),
                     (2,state,784,raw,30,values,59),
                     (2,state,784,C.byref(raw,1),30,values,60),
                     (2,state,784,raw,30,C.byref(memory,4),60)):
            self.assertEqual(lib.srl_lip_step(*args),1)
            self.assertEqual((bytes(memory),bytes(output)),before)
        self.assertEqual(lib.srl_lip_step(2,state,784,raw,30,values,60),0)
        self.assertEqual((memory[0],memory[-1]),(0xa5,0xa5))
        self.assertEqual(bytes(output[:4]),b'\x5a'*4)

    def test_dual_runtime_and_hosted_modules_select_rust_independently(self):
        with patch.dict(os.environ,SRANIPAL_LINUX_LIP_NUMERICS='rust'):
            tracker=LipTrackerDual()
            engine=HostedFacialModules()
        self.assertIsInstance(tracker.postprocessor,RustLipPostprocessor)
        self.assertIsInstance(tracker.legacy_postprocessor,RustLipPostprocessor)
        for kind,handle in ((9,0),(10,1),(15,2)):
            engine.create(kind,handle)
            engine.command(Command.INITIALIZE,kind,handle,0,1)
            engine.command(Command.START,kind,handle,1,2)
        for dest in (1,2):engine.link(0,dest,True)
        reference={10:LipPostprocessorV1(),15:LipPostprocessor()}
        for index in range(1,201):
            raw=np.linspace(.1,.8,30,dtype=np.float32);raw[0]=.9
            legacy,modern=tracker.process_raw(raw,frame_sequence=index,timestamp_ms=index)
            engine.feed(bytes(320000),raw,timestamp_ms=index,published_ns=index)
            for kind,frame in ((10,legacy),(15,modern)):
                self.assertEqual(bytes(frame.weights),reference[kind].step(raw).tobytes())
                self.assertEqual(engine.read(kind).fields[0],bytes(frame.weights))
                self.assertIsInstance(engine._modules[kind].processor,RustLipPostprocessor)
        untouched=bytes(tracker.postprocessor.memory)
        engine.command(Command.STOP,15,2,2,3)
        engine.command(Command.RELEASE,15,2,3,4)
        engine.command(Command.INITIALIZE,15,2,4,1)
        self.assertEqual(bytes(tracker.postprocessor.memory),untouched)
        self.assertEqual(bytes(engine._modules[15].processor.memory),untouched)

    def test_real_image_pipeline_matches_python_for_each_tracker_version(self):
        image=np.arange(320000,dtype=np.uint32).astype(np.uint8).reshape(400,800)
        for cls in (LipTracker,LipTrackerV1,LipTrackerDual):
            with self.subTest(cls=cls.__name__):
                with patch.dict(os.environ,SRANIPAL_LINUX_LIP_NUMERICS='python'):py=cls()
                with patch.dict(os.environ,SRANIPAL_LINUX_LIP_NUMERICS='rust'):rust=cls()
                for index in range(1,31):
                    a=py.process_image(image,frame_sequence=index,timestamp_ms=index*16)
                    b=rust.process_image(image,frame_sequence=index,timestamp_ms=index*16)
                    self.assertEqual(tuple(map(bytes,a if isinstance(a,tuple) else (a,))),
                                     tuple(map(bytes,b if isinstance(b,tuple) else (b,))))
                self.assertEqual(py.postprocessor.memory,rust.postprocessor.memory)
