from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from enrolled_sdk import use_enrolled_sdk_profile as setUpModule

from sranipal_linux import eye_validation, lip_validation


class ReferenceRecordingTests(unittest.TestCase):
    def test_recorders_run_with_standard_library_and_no_models(self):
        library = os.environ.get('SRANIPAL_TEST_LIBRARY')
        if not library:
            self.skipTest('native SDK test library not selected')
        source = Path(eye_validation.__file__).parent
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root/'sranipal_linux'
            package.mkdir()
            for module in ('__init__','frames','sdk_capture','eye_validation','lip_validation','lip_shapes'):
                shutil.copyfile(source/(module+'.py'),package/(module+'.py'))
            env = dict(os.environ, PYTHONPATH=str(root), SRANIPAL_LINUX_FRAME_DIR=str(root/'frames'))
            for kind in ('eye','lip-v1','lip-v2'):
                with self.subTest(kind=kind):
                    archive = root/(kind+'.bin')
                    result = subprocess.run([sys.executable,'-S','-c',_RECORD,kind,library,str(archive)],
                                            cwd=root,env=env,capture_output=True,text=True,timeout=10)
                    self.assertEqual(result.returncode,0,result.stderr)
                    self.assertEqual(json.loads(result.stdout)['frames_recorded'],1)
                    validator = eye_validation if kind == 'eye' else lip_validation
                    with redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(validator.main(['--replay',str(archive)]),0)
                    self.assertEqual(json.loads(output.getvalue())['frames_compared'],1)


_RECORD = """
import runpy,sys
from sranipal_linux.frames import EyeDataV2,LipWire,LipWireV1,publish
kind,lib,path=sys.argv[1:]
args=['--sdk-library',lib,'--record-only',path,'--frames','1']
if kind=='eye':
    publish(EyeDataV2(),eye_aux=bytes(20224))
    module='eye_validation'
else:
    version=kind[-1]
    publish(LipWire() if version=='2' else LipWireV1(),preview=bytes(320000))
    args+=['--version',version]
    module='lip_validation'
sys.argv=[module,*args]
runpy.run_module('sranipal_linux.'+module,run_name='__main__')
"""
