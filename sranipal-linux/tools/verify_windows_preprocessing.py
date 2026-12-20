"""Run the installer OpenCV DLL under Wine and compare both input tensors."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

import cv2
import numpy as np
from sranipal_linux.legacy_tvm import preprocess_image
from verify_preprocessing_reference import cases


def verify(dll):
    source = Path(__file__).with_name('windows_preprocessing.c').resolve()
    samples = list(cases())
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        local = root/'opencv_world310.dll'
        shutil.copyfile(dll, local)
        digest = hashlib.sha256(local.read_bytes()).hexdigest()
        if digest != '2f607dafd0f691e8868ed6074ba9f57d02ea0c521cf64d92782f87a518ae04b4':
            raise ValueError('Expected the OpenCV DLL from the 1.3.1.1 installer')
        subprocess.run(['winegcc', '-m64', str(source), '-o', 'oracle'], cwd=root, check=True)
        with (root/'inputs.bin').open('wb') as inputs:
            for _, _, image in samples:
                inputs.write(struct.pack('<I', image.shape[0]))
                inputs.write(image.tobytes())
        env = dict(os.environ, WINEDEBUG='-all', WINEPREFIX=str(root/'prefix'))
        try:
            subprocess.run([str(root/'oracle.exe')], cwd=root, env=env, check=True, timeout=90)
        finally:
            subprocess.run(['wineserver', '-k'], env=env, check=False, timeout=15)
            subprocess.run(['wineserver', '-w'], env=env, check=True, timeout=15)
        rows = []
        with (root/'tensors.bin').open('rb') as outputs:
            for layout, name, image in samples:
                actual = preprocess_image(image,layout)
                raw = outputs.read(actual.nbytes)
                expected = np.frombuffer(raw, dtype='<f4').reshape(actual.shape)
                mismatch = np.count_nonzero(actual.view('<u4') != expected.view('<u4'))
                rows.append(dict(layout=layout, input=name, compared=actual.size, mismatches=int(mismatch),
                                 input_sha256=hashlib.sha256(image.tobytes()).hexdigest(),
                                 reference_tensor_sha256=hashlib.sha256(raw).hexdigest(),
                                 max_absolute_error=float(np.max(np.abs(actual-expected)))))
            if outputs.read(1):
                raise ValueError('Unexpected additional Windows output')
    return {'opencv_world310_sha256': digest, 'backend': 'x64 Windows DLL under Wine, public C API',
            'wine_version': subprocess.check_output(['wine', '--version'], text=True).strip(),
            'linux_opencv_version': cv2.__version__, 'cases': rows, 'hardware_verified': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dll', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = verify(args.dll)
    args.output.write_text(json.dumps(report, indent=2)+'\n')
    raise SystemExit(int(any(row['mismatches'] for row in report['cases'])))
