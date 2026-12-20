#!/usr/bin/env python3
"""Run existing isolated original-instruction oracles with Rust selected.

No original DLL is loaded into the host process and no device I/O occurs.
These oracles call the public conversion functions; the environment selects
their Rust implementation for every comparison, including metadata/clock words.
"""
import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

from sranipal_linux.rust_tracking import default_library, library


def verify(camera, engine, sdk, rust_library):
    from verify_eye_measurements import verify as eye
    from verify_engine_eye_conversion import verify as engine_eye
    from verify_wearable_clock import verify as wearable_clock
    from verify_clock_encoding import verify as clock
    collecting=gc.isenabled()
    gc.disable()
    try:
        with patch.dict(os.environ,SRANIPAL_LINUX_TRACKING_NUMERICS='rust',
                        SRANIPAL_LINUX_RUST_LIBRARY=str(rust_library.resolve())):
            library()  # Fail before the reference run if the ABI is unavailable.
            results={'engine_measurements':engine_eye(engine),'sdk_measurements':eye(camera),
                     'wearable_header':wearable_clock(engine),'clock_words':clock(camera,sdk,engine)}
    finally:
        if collecting:gc.enable()
    return {
        'rust_library_sha256':hashlib.sha256(rust_library.read_bytes()).hexdigest(),
        'backend':'rust','original_comparison_cases':9009,'results':results,
        'limitations':[
            'Isolated original numeric instructions, not full application or live hardware behavior.',
            'Clock oracle additionally checks 1000 original performance-counter scaling cases; that helper is not part of this Rust port or the 9009 Rust comparisons.',
            'Linux monotonic epoch, synchronization sampling, USB decoding and field parsing are separate from these conversions.',
            'Fused conversion and partial-field validity policy are checked against Python separately; source code does not contain the migration fused ABI.'
        ]}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('camera','engine','sdk'):p.add_argument(name,type=Path)
    p.add_argument('--library',type=Path,default=default_library())
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args()
    result=verify(a.camera,a.engine,a.sdk,a.library)
    a.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result,indent=2))
