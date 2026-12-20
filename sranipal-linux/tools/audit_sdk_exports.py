#!/usr/bin/env python3
"""Compare the recorded Windows SDK export names to a built Linux library."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

ROOT=Path(__file__).resolve().parents[1]

def audit(library):
    library=Path(library).resolve(strict=True)
    inventory=json.loads((ROOT/'tests/fixtures/sdk-api-inventory.json').read_text())
    artifacts=inventory['artifacts']
    names={item['name'] for item in artifacts[0]['exports']}
    for artifact in artifacts[1:]:
        if {item['name'] for item in artifact['exports']}!=names:
            raise ValueError('Recorded Windows SDK export inventories differ')
    result=subprocess.run(['nm','-D','--defined-only',str(library)],check=True,capture_output=True,text=True)
    available=set()
    for line in result.stdout.splitlines():
        columns=line.split()
        if len(columns)==3 and columns[1] in ('T','W'):
            available.add(columns[2].split('@',1)[0])
    return {'schema':1,'library_sha256':hashlib.sha256(library.read_bytes()).hexdigest(),
            'windows_sdk_sha256':[artifact['sha256'] for artifact in artifacts],
            'windows_export_count':len(names),'present':sorted(names&available),'missing':sorted(names-available),
            'linux_only':sorted(available-names),
            'limitations':['Export presence does not prove ABI or behavior parity','No hardware validation']}

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('library',type=Path);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();report=audit(args.library)
    args.output.write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report,indent=2))
