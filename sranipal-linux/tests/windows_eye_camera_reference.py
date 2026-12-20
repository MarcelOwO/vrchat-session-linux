"""Camera-specific controlled inputs and checks for the original Windows module clients."""
from dataclasses import replace
import hashlib
import struct
import unittest

import numpy as np
from sranipal_linux.frames import Verbose
from test_eye_service_integration import desc, uint
from verify_windows_standalone_predictor_bypass import SOURCE

CAMERA_SCHEDULE = {
    0: ('create 11','init 11','start 11','factor 11 .007','create 14','init 14','link 14','start 14'),
    2: ('watch 11','watch 14'),
    4: ('sensitivity 11 0',),
    15: ('quiet',),
    22: ('stop 11',),
    28: ('start 11',),
    32: ('sensitivity 11 1',),
    36: ('sensitivity 11 .2',),
    47: ('unwatch 11','stop 11','release 11','init 11','start 11','factor 11 .2'),
    49: ('watch 11',),
    61: ('unwatch 11','stop 11','release 11','destroy 11'),
    64: ('create 11','init 11','start 11','factor 11 .2'),
    66: ('watch 11',),
    72: ('link 14','sensitivity 11 .09'),
    77: ('stop 11','quiet','start 11','unwatch 11','watch 11'),
    98: ('unwatch 11','unwatch 14'),
}


def camera_input(seq,offset,*,x_fixed):
    packet,offset = SOURCE(seq,offset,x_fixed=x_fixed)
    payload = bytearray(packet.payload)
    for j,field in enumerate((2,4,8,10,18,20)):
        prefix = desc(0x20bb9)+uint(field)+desc(0x31f42)
        head = payload.index(prefix)+len(prefix)
        for axis in range(3):
            start = head+9*axis
            if payload[start:start+5]!=bytes([3,0,0,0,4]):
                raise AssertionError(f'Expected signed 16.16 source component for field {field}')
            value = ((((seq*(axis+3+j)+7*j)%37)-18)*1536
                     + (49152 if j%2 and axis==2 else 0))
            struct.pack_into('>i',payload,start+5,value)
    return replace(packet,payload=bytes(payload)),offset


def verbose_parts(buf):
    verbose = Verbose.from_buffer_copy(buf)
    values = []
    for eye in (verbose.left,verbose.right,verbose.combined.eye):
        for vector in (eye.origin_mm,eye.direction):
            values.extend((vector.x,vector.y,vector.z))
            vector.x = vector.y = vector.z = 0.
    return tuple(values),bytes(verbose)


def decode_camera(buf, inputs):
    if len(buf) not in (20208,208):
        raise AssertionError(f'Unexpected camera payload length {len(buf)}')
    image_len=len(buf)-208
    seq,stamp = struct.unpack_from('<ii',buf,image_len)
    pixels=hashlib.sha256(buf[:image_len]).hexdigest()
    values,other=verbose_parts(buf[image_len+8:])
    if seq not in inputs or inputs[seq][:2]!=(stamp,pixels):
        raise AssertionError(f'Camera timestamp, pixels or sequence mismatch at {seq}')
    raw,source_other=verbose_parts(inputs[seq][2])
    if source_other!=other:
        raise AssertionError(f'Non-gaze verbose camera data changed at {seq}')
    return dict(sequence=seq,pixels=pixels,values=values,raw=raw,other=hashlib.sha256(other).hexdigest())


def camera_witnesses(rows,wearable=False):
    check=unittest.TestCase()
    # Create/Start or Release/Initialize has no camera image until its next feed.
    for step in (0,47,64):
        check.assertEqual(rows[step][11]['status'],13,step)
    for step in range(22,28):
        check.assertEqual(rows[step][11]['status'],-1,step)
    check.assertEqual(rows[28][11]['poll']['sequence'],rows[1][11]['poll']['sequence']+21)
    for step in (() if wearable else range(23,29)):
        check.assertEqual(rows[step][11]['callback_count'],rows[22][11]['callback_count'],
                          ('camera callback while stopped or on cached Start',step,
                           [(i,rows[i][11]['callback_count'],rows[i][11].get('callback',{}).get('sequence'))
                            for i in range(22,29)]))
        check.assertEqual(rows[step][14]['poll']['sequence'],rows[22][14]['poll']['sequence'])
    for step in (() if wearable else range(62,73)):
        check.assertEqual(rows[step][14]['poll']['sequence'],rows[61][14]['poll']['sequence'])
    if not wearable:
        check.assertEqual(rows[77][11]['callback_count'],0)
        check.assertNotIn('callback',rows[77][11])
        check.assertEqual(rows[78][11]['callback']['sequence'],rows[78][11]['poll']['sequence'])
    changed = [False]*18
    for step in list(range(7,22))+list(range(39,47))+list(range(50,60)):
        sample = rows[step][11]['poll']
        for i,(a,b) in enumerate(zip(sample['values'],sample['raw'])):
            changed[i] |= abs(a-b)>1e-4
    check.assertTrue(all(changed),f'Unexercised gaze components {changed}')
    for step in (*range(33,37),*range(65,73)):
        sample=rows[step][11]['poll']
        check.assertEqual(sample['values'],sample['raw'],step)


def verify_camera(sdk,host,trial,*,wearable=False):
    hashes,native,ticks=trial(sdk,host,camera=True,wearable=wearable)
    _,python,_=trial(sdk,None,camera=True,gaze_ticks=ticks,wearable=wearable)
    check=unittest.TestCase()
    camera_witnesses(python,wearable)
    camera_witnesses(native,wearable)
    kinds=(11,) if wearable else (11,14)
    reads={kind:{'poll':0,'callback':0} for kind in kinds}
    errors={kind:0. for kind in kinds}
    filtered_components=set()
    for i,(a,b) in enumerate(zip(native,python,strict=True)):
        check.assertEqual(a.keys(),b.keys())
        for kind in a:
            left,right=a[kind],b[kind]
            check.assertEqual(left.keys(),right.keys(),(i,kind,left.get('status'),right['status']))
            check.assertEqual(left['status'],right['status'],(i,kind))
            for key in ('poll','callback'):
                if key not in left:
                    continue
                got,want=left[key],right[key]
                check.assertEqual(got['sequence'],want['sequence'],(i,kind,key))
                check.assertEqual(got['pixels'],want['pixels'],(i,kind,key))
                if kind==11:
                    check.assertEqual(got['other'],want['other'],(i,kind,key))
                    check.assertEqual(got['raw'],want['raw'],(i,kind,key))
                    filtered_components.update(j for j,(x,y) in enumerate(zip(want['values'],want['raw']))
                                               if abs(x-y)>1e-4)
                np.testing.assert_allclose(got['values'],want['values'],rtol=2e-5,atol=2e-5,
                                           err_msg=f'step {i}, kind {kind}, {key}')
                errors[kind]=max(errors[kind],max(abs(x-y) for x,y in zip(got['values'],want['values'])))
                reads[kind][key]+=1
    return dict(sdk=hashes['SRanipal'],client=hashes['ViveSR_Client'],steps=len(native),matched=reads,
                max_absolute_difference=errors,filtered_camera_components=len(filtered_components),
                quiet_source_windows_ms=[650,650],
                late_subscriber_quiet_ms=None if wearable else 200,stale_inode_getter_status_after_exit={k:13 for k in kinds},wearable_only=wearable,
                witnesses=[dict(step=i,actions=list(ops),modules={k:dict(status=row['status'],
                           sequence=row.get('poll',{}).get('sequence')) for k,row in native[i].items()})
                           for i,ops in CAMERA_SCHEDULE.items()])
