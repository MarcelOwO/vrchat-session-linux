#!/usr/bin/env python3
"""Compare Rust lip numerics with Python and optional original instruction slices."""
import argparse
import gc
import hashlib
import json
from pathlib import Path
import struct

import numpy as np

from sranipal_linux.lip_postprocess import LipPostprocessor
from sranipal_linux.lip_postprocess_v1 import LipPostprocessorV1
from sranipal_linux.rust_lip import RustLipPostprocessor, default_library
from verify_lip_postprocess import trajectories


def verify(library, dll=None):
    # The existing Unicorn oracle requires its dynamic register types to remain
    # alive throughout a long comparison. This process is a bounded verifier.
    if dll is not None:
        from lip_oracle import LipOracle
        gc.disable()
    cases = []
    for version, constructor in ((1, LipPostprocessorV1), (2, LipPostprocessor)):
        for name, frames in trajectories():
            rust = RustLipPostprocessor(version, library=library)
            python = constructor()
            original = LipOracle(dll, version=version) if dll is not None else None
            assert rust.memory == python.memory, 'Initial Python/Rust state differs'
            if original is not None:
                assert bytes(rust.memory)[0x90:] == original.state()[0x90:]
            inputs, outputs, states = (hashlib.sha256() for _ in range(3))
            for index, raw in enumerate(frames):
                expected = python.step(raw)
                actual = rust.step(raw)
                if actual.tobytes() != expected.tobytes() or rust.memory != python.memory or rust.output.tobytes() != python.output.tobytes():
                    raise AssertionError(f'v{version} {name} frame{index}: Python/Rust output or state differs')
                if original is not None:
                    reference = struct.pack(f'<{len(actual)}f', *original.step(raw))
                    if actual.tobytes() != reference or bytes(rust.memory)[0x90:] != original.state()[0x90:]:
                        raise AssertionError(f'v{version} {name} frame{index}: original/Rust output or state differs')
                inputs.update(raw.tobytes()); outputs.update(actual.tobytes()); states.update(rust.memory)
            cases.append({'version':version, 'case':name, 'frames':len(frames),
                'inputs_sha256':inputs.hexdigest(), 'outputs_sha256':outputs.hexdigest(),
                'states_sha256':states.hexdigest(), 'python_full_state_and_storage_bit_exact':True,
                'original_visible_outputs_and_numeric_state_bit_exact':True if original is not None else None})
    return {'library':str(Path(library).resolve()),
        'library_sha256':hashlib.sha256(Path(library).read_bytes()).hexdigest(),
        'dll_sha256':hashlib.sha256(Path(dll).read_bytes()).hexdigest() if dll is not None else None,
        'frames_compared':sum(case['frames'] for case in cases), 'cases':cases,
        'method':'Rust release library through its C ABI; Python reference and optional isolated original numeric instructions in Unicorn',
        'hardware_accessed':False, 'vendor_process_started':False,
        'limits':['Finite synthetic trajectories do not prove all possible inputs.',
                  'Original comparison covers the numeric slice and state0x90..0x30f, not model inference, camera acquisition or worker scheduling.',
                  'No end-to-end performance or physical accuracy claim follows from numerical equivalence.']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--library', type=Path, default=default_library())
    parser.add_argument('--dll', type=Path, help='Optional authorized original LPredictionModule.dll')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = verify(args.library, args.dll)
    args.output.write_text(json.dumps(result, indent=2)+'\n')
    print(f"Compared {result['frames_compared']} frames across both lip versions")
