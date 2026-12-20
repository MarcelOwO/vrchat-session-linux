"""CLI thread policy must take effect before the first NumPy import."""
import json
import os
import subprocess
import sys
import unittest


class InferenceThreadTests(unittest.TestCase):
    def test_eye_cli_sets_policy_before_parser_imports_inference_and_keeps_overrides(self):
        script = """
import os,sys,json
from unittest.mock import patch
from sranipal_linux import eye_service_cli as cli
original = cli.parser
def parser():
    assert 'numpy' not in sys.modules
    print(json.dumps({name:os.environ.get(name) for name in keys}))
    return original()
keys=('OPENBLAS_NUM_THREADS','OPENBLAS_DEFAULT_NUM_THREADS','GOTO_NUM_THREADS','OMP_NUM_THREADS')
with patch.object(os,'sched_getaffinity',return_value=set(range(int(sys.argv[1])))), patch.object(cli,'parser',parser), patch.object(cli,'run',return_value=0):
    raise SystemExit(cli.main(['--device','unused','--channel','0','--info-method','read',
                               '--response-profile','platform-service','--clock-method','ctrl1','--sync-interval','2']))
"""
        keys = ('OPENBLAS_NUM_THREADS','OPENBLAS_DEFAULT_NUM_THREADS','GOTO_NUM_THREADS','OMP_NUM_THREADS')
        env = {k:v for k,v in os.environ.items() if k not in (*keys, 'SRANIPAL_LINUX_EYE_TRIAL')}
        for cpus, inherited, expected in ((64,{},'4'),(2,{},'2'),(1,{},'1'),
                *((64,{key:'3'},'3' if key=='OPENBLAS_NUM_THREADS' else None) for key in keys)):
            with self.subTest(cpus=cpus,inherited=inherited):
                child = subprocess.run([sys.executable,'-c',script,str(cpus)], env={**env,**inherited},
                                       capture_output=True,text=True,check=True,timeout=10)
                policy = json.loads(child.stdout)
                self.assertEqual(policy['OPENBLAS_NUM_THREADS'],expected)
                for key, value in inherited.items():
                    self.assertEqual(policy[key],value)
