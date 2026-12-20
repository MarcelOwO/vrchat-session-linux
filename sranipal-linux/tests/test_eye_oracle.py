"""Original-instruction emulator boundary tests, not eye-tracking tests."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest

AVAILABLE=bool(importlib.util.find_spec("unicorn") and importlib.util.find_spec("pefile"))

@unittest.skipUnless(AVAILABLE,"optional instruction-emulation dependencies absent")
class EyeOracleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.environ.get("SRANIPAL_ASSET_DIR"):
            raise unittest.SkipTest("Set SRANIPAL_ASSET_DIR for private reference files")
        cls.dll=Path(os.environ["SRANIPAL_ASSET_DIR"])/"EyePredictionModule.dll"
        if not cls.dll.exists():raise unittest.SkipTest("private source DLL absent")
        cls.tools=Path(__file__).resolve().parents[1]/"tools"
        sys.path.insert(0,str(cls.tools))
        from eye_oracle import EyeOracle
        cls.oracle_type=EyeOracle

    @classmethod
    def tearDownClass(cls):sys.path.remove(str(cls.tools))

    def test_wrong_dll_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"wrong.dll";path.write_bytes(b"not the supplied artifact")
            with self.assertRaises(ValueError):self.oracle_type(path)

    def test_initializer_and_numeric_temporary_lifetimes(self):
        oracle=self.oracle_type(self.dll)
        self.assertEqual(len(oracle.state()),0x360)
        for _ in range(40):
            result=oracle.step([1,.5,.5,.3,.4])
            self.assertEqual(len(result),30)
            self.assertFalse(oracle.allocations)
        self.assertEqual(set(oracle.import_calls),{"malloc","free","memmove"})

    def test_windows_side_effect_import_is_not_modeled(self):
        oracle=self.oracle_type(self.dll)
        with self.assertRaisesRegex(RuntimeError,"Unsupported eye oracle import"):
            oracle._import("QueryPerformanceCounter")

    def test_bad_input_rejected_before_advancing_state(self):
        oracle=self.oracle_type(self.dll);before=oracle.state()
        for raw in ([0]*4,[0]*6,[float("nan")]*5,[-1]*5):
            with self.assertRaises(ValueError):oracle.step(raw)
            self.assertEqual(oracle.state(),before)
        with self.assertRaises(ValueError):oracle.step([1]*5,left_origin_valid=1)

    def test_repeatable_reference_with_explicit_metadata(self):
        first,second=self.oracle_type(self.dll),self.oracle_type(self.dll)
        for i in range(70):
            raw=[float(i>29),.2,.7,.4,.3]
            flags=dict(left_origin_valid=i%2==0,right_origin_valid=i%3==0)
            self.assertEqual(first.step(raw,**flags),second.step(raw,**flags))
            self.assertEqual(first.state(),second.state())

if __name__=="__main__":unittest.main()
