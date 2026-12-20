"""Source-derived state-machine tests; live hardware is not involved."""
import importlib.util
import os
from pathlib import Path
import sys
import unittest
import numpy as np
from sranipal_linux.lip_postprocess import LipPostprocessor

def neutral():
    raw=np.zeros(30,dtype=np.float32)
    raw[[0,1,2,3,5,6]]=[1,.5,.5,.25,.5,.5]
    return raw

class LipPostprocessTests(unittest.TestCase):
    def test_warmup_and_first_filtered_output(self):
        processor=LipPostprocessor()
        for _ in range(25):
            self.assertFalse(np.any(processor.step(neutral())))
        result=processor.step(neutral())
        self.assertEqual(result.shape,(60,))
        self.assertEqual(result.dtype,np.float32)
        self.assertEqual(result[3],np.float32(.5)*np.float32(1/3))
        self.assertFalse(np.any(result[42:]))

    def test_caller_zeros_output_during_reacquisition(self):
        processor=LipPostprocessor()
        for _ in range(35):processor.step(neutral())
        absent=neutral();absent[0]=0
        self.assertFalse(np.any(processor.step(absent)))
        for _ in range(26):
            self.assertFalse(np.any(processor.step(neutral())))
        self.assertTrue(np.any(processor.step(neutral())))

    def test_prolonged_absence_resets_numeric_history(self):
        processor=LipPostprocessor()
        for _ in range(200):processor.step(neutral())
        absent=neutral();absent[0]=np.float32(.1)
        for _ in range(27):result=processor.step(absent)
        self.assertEqual(result[37],np.float32(.1))
        self.assertFalse(np.any(result[:37]))
        self.assertFalse(np.any(processor.values[0x178//4:0x178//4+33]))
        np.testing.assert_array_equal(processor.values[0x12c//4:0x12c//4+4],np.full(4,.5,np.float32))

    def test_invalid_input_does_not_mutate_state(self):
        processor=LipPostprocessor()
        for value in (np.zeros(29),np.full(30,np.nan),np.full(30,np.inf),np.full(30,-1)):
            before=bytes(processor.memory),processor.output.tobytes()
            with self.assertRaises(ValueError):processor.step(value)
            self.assertEqual(before,(bytes(processor.memory),processor.output.tobytes()))

    def test_returned_output_is_not_mutable_internal_state(self):
        processor=LipPostprocessor();result=processor.step(neutral());result.fill(42)
        self.assertFalse(np.any(processor.output))

    @unittest.skipUnless(importlib.util.find_spec("unicorn") and importlib.util.find_spec("pefile"),
                         "optional original-instruction oracle dependencies unavailable")
    def test_original_instruction_oracle_trajectories(self):
        if not os.environ.get("SRANIPAL_ASSET_DIR"):
            raise unittest.SkipTest("Set SRANIPAL_ASSET_DIR for private reference files")
        dll=Path(os.environ["SRANIPAL_ASSET_DIR"])/"LPredictionModule.dll"
        if not dll.exists():self.skipTest("private source DLL not available")
        tools=Path(__file__).resolve().parents[1]/"tools"
        sys.path.insert(0,str(tools))
        try:
            from verify_lip_postprocess import verify
            result=verify(dll)
        finally:sys.path.remove(str(tools))
        self.assertGreaterEqual(result["frames_compared"],4000)
        self.assertFalse(result["hardware_accessed"])

if __name__=="__main__":unittest.main()
