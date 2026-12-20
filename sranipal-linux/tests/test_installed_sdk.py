"""Compile and run C and C++ readers using only the installed SDK."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from enrolled_sdk import ENROLLED_CONFIG
from sranipal_linux.frames import EyeDataV2, LipWire, LipWireV1, publish
from sranipal_linux.lip_shapes import LipShapeV2


ROOT = Path(__file__).resolve().parents[1]
READER = """
#include <sranipal_linux.h>
#include <assert.h>
#include <string.h>

int main(void) {
    const char *version = NULL;
    SREyeData legacy_eye;
    SREyeDataV2 eye;
    SRLipData legacy_lip;
    SRLipDataV2 lip;
    memset(&legacy_eye, 0, sizeof legacy_eye);
    memset(&eye, 0, sizeof eye);
    memset(&legacy_lip, 0, sizeof legacy_lip);
    memset(&lip, 0, sizeof lip);
    assert(SRanipal_GetVersion(&version) == SR_WORK && version && *version);
    assert(Initial(SR_EYE_V1, NULL) == SR_WORK);
    assert(Initial(SR_EYE_V2, NULL) == SR_WORK);
    assert(Initial(SR_LIP_V1, NULL) == SR_WORK);
    assert(Initial(SR_LIP_V2, NULL) == SR_WORK);
    assert(GetEyeData(&legacy_eye) == SR_WORK && legacy_eye.frame_sequence == 42);
    assert(GetEyeData_v2(&eye) == SR_WORK && eye.frame_sequence == 42);
    assert(eye.verbose.left.validity == (SR_VALID_GAZE_DIRECTION | SR_VALID_EYE_OPENNESS));
    assert(eye.verbose.left.direction.x == -0.5f && eye.verbose.left.openness == 0.25f);
    assert(eye.verbose.right.validity == (SR_VALID_GAZE_ORIGIN | SR_VALID_PUPIL_DIAMETER |
                                         SR_VALID_PUPIL_POSITION));
    assert(GetLipData(&legacy_lip) == SR_WORK && legacy_lip.frame == 43);
    assert(legacy_lip.weights[0] == 0.875f);
    assert(GetLipData_v2(&lip) == SR_WORK && lip.frame == 44);
    /* FACIAL_CHECKS */
    assert(Release(SR_LIP_V2) == SR_WORK && Release(SR_LIP_V1) == SR_WORK);
    assert(Release(SR_EYE_V2) == SR_WORK && Release(SR_EYE_V1) == SR_WORK);
    return 0;
}
"""


@unittest.skipUnless(all(shutil.which(x) for x in ('cmake', 'cc', 'c++')), 'CMake and both compilers required')
class InstalledSdkTest(unittest.TestCase):
    def test_consumers_use_the_installed_headers_and_library(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            build, prefix, frames = root / 'build', root / 'prefix', root / 'frames'
            subprocess.run(['cmake', '-S', ROOT, '-B', build, '-DSRANIPAL_BUILD_OPENXR_OVERLAY=OFF'],
                           check=True, stdout=subprocess.DEVNULL)
            subprocess.run(['cmake', '--build', build], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(['cmake', '--install', build, '--prefix', prefix], check=True, stdout=subprocess.DEVNULL)
            checks = []
            lip = LipWire(frame=44)
            for shape in LipShapeV2:
                token = re.sub(r'(?<=[a-z])(?=[A-Z])', '_', shape.name).upper()
                lip.weights[shape] = (shape + 1) / 64
                checks.append(f'assert(lip.weights[SR_LIP_V2_{token}] == {shape + 1}.0f / 64);')
            code = READER.replace('/* FACIAL_CHECKS */', '\n    '.join(checks))
            eye = EyeDataV2(frame_sequence=42)
            eye.verbose.left.validity, eye.verbose.right.validity = 10, 21
            eye.verbose.left.direction.x, eye.verbose.left.openness = -0.5, 0.25
            legacy_lip = LipWireV1(frame=43)
            legacy_lip.weights[0] = 0.875
            env = {k: v for k, v in os.environ.items() if not k.startswith('SRANIPAL_')}
            env.update(SRANIPAL_LINUX_FRAME_DIR=str(frames), SRANIPAL_LINUX_HID_NODE='frame',
                       SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG), LD_LIBRARY_PATH=str(prefix / 'lib'))
            for compiler, language in (('cc', 'c'), ('c++', 'c++')):
                with self.subTest(language=language):
                    reader = root / 'reader'
                    subprocess.run([compiler, '-x', language, '-', '-I', prefix / 'include',
                                    '-L', prefix / 'lib', '-lSRanipal', '-o', reader],
                                   cwd=root, input=code, text=True, check=True)
                    publish(eye, frames)
                    publish(legacy_lip, frames)
                    publish(lip, frames)
                    subprocess.run([reader], cwd=root, env=env, timeout=5, check=True)
