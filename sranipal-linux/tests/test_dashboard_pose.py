import json
import ctypes
import struct
from pathlib import Path
import unittest

from sranipal_linux.dashboard_pose import dashboard_world_ray
from sranipal_linux.dashboard_gaze import dashboard_local_ray
from sranipal_linux.frames import SingleEye

REPLAY = Path(__file__).resolve().parents[1] / 'tests/fixtures' / 'dashboard-gaze-ray.json'


class DashboardPoseTests(unittest.TestCase):
    def test_original_managed_quaternion_and_translation(self):
        fixtures = json.loads(REPLAY.read_text())['original_managed_replay']['poses']
        for name, fixture in fixtures.items():
            with self.subTest(pose=name):
                elements = fixture['openvr_rows']
                rows = [elements[offset:offset+4] for offset in (0, 4, 8)]
                origin, direction = dashboard_world_ray(rows, fixture['local_openvr_origin'],
                                                       fixture['local_openvr_dir'])
                for actual, expected in (
                    (origin, fixture['managed_unit_scale_world_origin']),
                    (direction, fixture['managed_unit_scale_world_dir']),
                ):
                    for value, reference in zip(actual, expected, strict=True):
                        self.assertAlmostEqual(value, reference, places=6)

    def test_local_rays_match_original_managed_replay(self):
        fixtures = json.loads(REPLAY.read_text())['original_managed_replay']['rays']
        bits, = struct.unpack('=I',struct.pack('=f',1.e-5))
        directions = {name: (struct.unpack('=f', struct.pack('=I',bits+step))[0],0,0)
                      for name,step in (('epsilon_below',-1),('epsilon',0),('epsilon_above',1))}
        directions.update(zero=(0,0,0), nan_component=(float('nan'),0,1))
        for name, fixture in fixtures.items():
            with self.subTest(case=name):
                i = {'left':0,'right':1}.get(name,2)
                eye = SingleEye()
                eye.validity = {'origin_only':1,'both_bits':3}.get(name,2)
                eye.origin_mm.x,eye.origin_mm.y,eye.origin_mm.z = 123+i,-42-i,512+i
                eye.direction.x,eye.direction.y,eye.direction.z = directions.get(name,(3,-4,0))
                ray = dashboard_local_ray(eye)
                if not fixture['valid'] or not any(fixture['unity_direction']):
                    self.assertIsNone(ray)
                    continue
                for actual, source in zip(ray, ('unity_origin_m','unity_direction'), strict=True):
                    x,y,z = fixture[source]
                    self.assertEqual(actual, tuple(ctypes.c_float(v).value for v in (x,y,-z)))
