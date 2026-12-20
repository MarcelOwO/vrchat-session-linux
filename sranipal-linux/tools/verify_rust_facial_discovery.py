#!/usr/bin/env python3
"""Compare native preference classification against original selector instructions.

Linux sysfs inventory, stable identities and ambiguity rejection are deliberate
adaptations. No device enumeration, probes, vendor process or hardware access.
"""
import argparse
import hashlib
import json
from pathlib import Path
import random
from dataclasses import replace
from sranipal_linux.rust_facial_discovery import metadata, select
from sranipal_linux.rust_library import default_library
from sranipal_linux.lip_discovery import FacialCameraCandidate, FacialDiscoveryError
from verify_facial_discovery_reference import Camera, reference_selection, EXPECTED_SHA256, REA_EVIDENCE


def verify(path):
    if hashlib.sha256(path.read_bytes()).hexdigest()!=EXPECTED_SHA256:raise ValueError('Unexpected original DLL')
    rng=random.Random(714)
    names=[b'',b'Other',b'HTC Multimedia Camera',b'USB Camera-OV580',b'htc multimedia camera',b'HTC Multimedia Camera ',b'USB Camera-OV580 suffix',b' USB Camera-OV580',b'VIVE Pro Multimedia Camera']
    cases=[]
    for i in range(300):
        vid,pid=rng.choice([(0x0bb4,0x0321),(0x05a9,0x0581),(0x0bb4,0x0320),(0,0),(0xffff,0xffff)])
        name=rng.choice(names)
        if i%7==0:name+=bytes([rng.randrange(33,127)])
        camera=Camera(vid,pid,name)
        # Infer preference through two source executions: whether it matches,
        # and whether it displaces an earlier known fallback candidate.
        original=reference_selection(path,[camera])
        rank=None if original.index is None else (0 if reference_selection(path,[Camera(name=b'USB Camera-OV580'),camera]).index==1 else 1)
        candidate=FacialCameraCandidate('/dev/video7',f'{vid:04x}:{pid:04x}',name.decode('ascii'),0,'/sys/fixture/iface')
        actual=metadata(candidate,priority=True)
        if actual!=rank:raise AssertionError(f'Native/source rank mismatch {i}: {actual}!={rank}')
        cases.append(dict(usb_id=candidate.usb_id,name=candidate.name,rank=rank))
    base=FacialCameraCandidate('/dev/video7','0bb4:0321','HTC Multimedia Camera',0,'/sys/fixture/iface')
    duplicate=replace(base,node='/dev/video8')
    if reference_selection(path,[Camera(0x0bb4,0x0321,b'HTC Multimedia Camera')]*2).index!=0:raise AssertionError('Source first-match changed')
    try:select([base,duplicate])
    except FacialDiscoveryError:pass
    else:raise AssertionError('Linux ambiguity policy weakened')
    if select([base,duplicate],node=duplicate.node) is not duplicate:raise AssertionError('Explicit selection changed')
    return dict(original_sha256=EXPECTED_SHA256,rea_evidence=REA_EVIDENCE,rust_library_sha256=hashlib.sha256(default_library().read_bytes()).hexdigest(),cases=cases,
                ambiguity=dict(original='first enumerated preferred match',linux='reject equal-ranked candidates unless explicit node or unique format-confirmed selection'),
                scope='Native pure classifier compared to original selector at mocked positive helper boundaries. Sysfs inventory, permission/identity checks, stable hashes, reconnect and TRY_FMT are Linux adaptations; no hardware or Windows helper failures executed.')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('dll',type=Path);p.add_argument('--output',type=Path,required=True)
    args=p.parse_args();result=verify(args.dll);args.output.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(dict(classifier_cases=len(result['cases']),output=str(args.output))))
