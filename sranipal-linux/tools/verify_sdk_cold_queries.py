"""Compare observable pre-initialization SDK getter and cleanup results in fresh processes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def verify(linux_library, sdk_paths):
    source = Path(__file__).with_name('sdk_cold_queries.c').resolve()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        env = {k:v for k,v in os.environ.items() if not k.startswith('SRANIPAL_LINUX_')}
        env.update(SRANIPAL_LINUX_FRAME_DIR=directory, WINEDEBUG='-all', WINEPREFIX=str(root/'prefix'))
        subprocess.run(['cc', str(source), '-ldl', '-o', 'local'], cwd=root, check=True)
        subprocess.run(['winegcc', '-m64', '-DPROBE_WINDOWS', str(source), '-o', 'probe'], cwd=root, check=True)
        def observations(args):
            return subprocess.check_output(args, cwd=root, env=env, text=True, timeout=60).splitlines()
        linux = observations([root/'local', linux_library.resolve(strict=True)])
        references = []
        try:
            for sdk in sdk_paths:
                hashes = {}
                for name in ('SRanipal','ViveSR_Client','libHTC_License','nanomsg','SRWorks_Log'):
                    path = sdk/(name+'.dll')
                    shutil.copyfile(path, root/path.name)
                    hashes[name] = hashlib.sha256((root/path.name).read_bytes()).hexdigest()
                if hashes['SRanipal'] not in {
                    '58aaa3ba3e3c3501af79cf80d2c0deed584a7927742beac3a78511b8c328e83e',
                    'ad7cc9e96c00c7d5a04f1391358a1307d16dd4d4f6509e2b5364d3c5e63f7df7'
                }:
                    raise ValueError('Unexpected Windows SDK build')
                windows = observations([root/'probe.exe', './SRanipal.dll'])
                references.append(dict(dll_hashes=hashes, observations=windows, matches_linux=windows==linux))
        finally:
            subprocess.run(['wineserver', '-k'], env=env, check=False, timeout=15)
            subprocess.run(['wineserver', '-w'], env=env, check=True, timeout=15)
    return {'linux_observations':linux, 'reference_builds':references,
            'format':'Getter rows contain return code and changed output bytes (offset=value); GetStatus rows contain return code and final int32. The image query records its return code, frame mutation and returned pointer presence. Setter, clock update, callback and Release rows contain the return code.',
            'scope':'Fresh x64 process, before Initial, getter output buffers supplied, null status pointer, legacy image query with null destination pointers, clock update, five gaze sensitivity inputs, calibration release, start command and last-error polling with a sentinel output, callback registration/removal with a function or null, release selectors -1 through 8, no device session.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('linux_library', type=Path)
    parser.add_argument('sdk_directories', type=Path, nargs='+')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = verify(args.linux_library, args.sdk_directories)
    args.output.write_text(json.dumps(report, indent=2)+'\n')
    raise SystemExit(int(not all(build['matches_linux'] for build in report['reference_builds'])))
