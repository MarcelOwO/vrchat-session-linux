from contextlib import ExitStack
import ctypes as C
from datetime import datetime, timedelta
import json
import os
import shlex
import sys
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from sranipal_linux import calibration_dashboard as dashboard
from sranipal_linux.calibration_log import calibration_age, last_calibration, record_calibration_success
from sranipal_linux.frames import SingleEye
from sranipal_linux.openvr_calibration_presenter import Matrix34


class RegistrationTests(unittest.TestCase):
    def test_steamvr_launched_environment_finds_sibling_sdk_presenter(self):
        with tempfile.TemporaryDirectory() as root:
            helper = Path(root)/'sranipal-linux-calibrate-vr'
            helper.touch(mode=0o700)
            with patch.object(dashboard.sys, 'executable', str(Path(root)/'python')), patch.dict(os.environ, PATH='/usr/bin'):
                dashboard._presenter_environment()
                dashboard._presenter_environment()
                self.assertEqual(os.environ['PATH'], root+':/usr/bin')

    def test_register_autolaunch_and_unregister(self):
        with tempfile.TemporaryDirectory() as root:
            binary = Path(root)/'venv with spaces'/'bin'/'sranipal-linux-dashboard'
            binary.parent.mkdir(parents=True)
            binary.touch(mode=0o700)
            path = Path(root)/'steam'/'dashboard.vrmanifest'
            methods = {i:Mock(return_value=0) for i in (0,1,9,12,17)}
            vr = Mock()
            vr.function.side_effect=lambda name,index,*args:methods[index]
            dashboard.register(vr, binary=binary, path=path, sdk_library=str(binary.parent/'SDK with spaces.so'))
            manifest = json.loads(path.read_text())['applications'][0]
            self.assertEqual((manifest['app_key'],manifest['binary_path_linux']),
                             (dashboard.KEY.decode(), str(binary)))
            self.assertTrue(manifest['is_dashboard_overlay'])
            self.assertEqual(shlex.split(manifest['arguments']),['--sdk-library', str(binary.parent/'SDK with spaces.so')])
            methods[0].assert_called_once_with(os.fsencode(path), False)
            methods[17].assert_called_once_with(dashboard.KEY, True)
            methods[9].assert_called_once_with(dashboard.KEY)
            methods[12].return_value = 500
            dashboard.register(vr, binary=binary, path=path)
            methods[9].assert_called_once()
            methods[1].return_value = 107
            with self.assertRaisesRegex(RuntimeError,'107'):
                dashboard.register(vr, binary=None, path=path, remove=True)
            self.assertTrue(path.exists())
            methods[1].return_value = 0
            dashboard.register(vr, binary=None, path=path, remove=True)
            self.assertFalse(path.exists())


class HistoryTests(unittest.TestCase):
    def test_record_and_existing_windows_ini(self):
        with tempfile.TemporaryDirectory() as root:
            imported = Path(root)/'original.ini'
            original = '[UserConfig]\r\nAcceptEULA=1\r\n[CalibrationLog]\r\nEverCalibrated=1\r\nLastCalibrationDate=20251128181308\r\n'.encode('utf-16')
            imported.write_bytes(original)
            with patch.dict(os.environ, XDG_STATE_HOME=root, SRANIPAL_LINUX_USER_CONFIG=str(imported)):
                self.assertEqual(last_calibration(), datetime(2025,11,28,18,13,8))
                now = datetime(2026,11,13,20,2,17)
                record_calibration_success(now=now)
                self.assertEqual(last_calibration(), now)
                self.assertEqual(original,imported.read_bytes())
                stored = Path(root)/'sranipal-linux'/'calibration-history.ini'
                self.assertEqual(stored.stat().st_mode & 0o777,0o600)
                self.assertIn('LastCalibrationDate=20261113200217',stored.read_text())

    def test_english_time_boundaries_and_unset_record(self):
        when = datetime(2026,1,1)
        for delta,expected in ((0,'1 minute ago'),(119,'1 minute ago'),(120,'2 minutes ago'),
                               (3600,'1 hour ago'),(86400,'1 day ago'),(7*86400+86399,'7 days ago')):
            self.assertEqual(calibration_age(when,when+timedelta(seconds=delta)),expected)
        self.assertEqual(calibration_age(when,when+timedelta(days=8)),when.strftime('%x %H:%M'))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'history.ini'
            path.write_text('[CalibrationLog]\nEverCalibrated=0\nLastCalibrationDate=19700101\n')
            self.assertIsNone(last_calibration(path=path))


class OverlayTests(unittest.TestCase):
    def test_gaze_uses_combined_direction_and_transforms_to_tracking_space(self):
        eye = SingleEye()
        eye.origin_mm.x, eye.origin_mm.y, eye.origin_mm.z = 1,2,3
        eye.direction.x, eye.direction.y, eye.direction.z = 0.25,.5,1.
        pose = Matrix34()
        for row, values in enumerate(((0.,-1.,0.,10.),(1.,0.,0.,20.),(0.,0.,1.,30.))):
            pose.m[row][:] = values
        self.assertIsNone(dashboard.gaze_ray(eye,pose,1))
        eye.validity = 2
        ray = dashboard.gaze_ray(eye,pose,1)
        for a,b in zip(ray.origin,(9.998,20.001,29.997)):
            self.assertAlmostEqual(a,b,places=5)
        import math
        length = math.hypot(.5,.25,1.)
        for actual, expected in zip(ray.direction, (-.5,-.25,-1.)):
            self.assertAlmostEqual(actual, expected/length, places=6)
        self.assertEqual(ray.space,1)
        eye.direction.x,eye.direction.y,eye.direction.z = 0,0,1e-6
        self.assertIsNone(dashboard.gaze_ray(eye,pose,1))

    def test_linux_event_and_intersection_abi_matches_openvr_c_header(self):
        import shutil
        import subprocess
        cc = shutil.which('cc')
        if not cc or not Path('/usr/include/openvr/openvr_capi.h').is_file():
            self.skipTest('OpenVR development header and C compiler required')
        source = ['#include <stddef.h>', '#include <openvr/openvr_capi.h>']
        for ctype, binding, fields in (
            ('VREvent_t', dashboard._Event, [('data','data')]),
            ('VREvent_Mouse_t', dashboard._Mouse, [('cursorIndex','cursor')]),
            ('TrackedDevicePose_t', dashboard._Pose, [('bPoseIsValid','valid'),('bDeviceIsConnected','connected')]),
            ('VROverlayIntersectionParams_t', dashboard._Ray, [('eOrigin','space')]),
            ('VROverlayIntersectionResults_t', dashboard._Hit, [('vUVs','uv'),('fDistance','distance')])
        ):
            source.append(f'_Static_assert(sizeof(struct {ctype}) == {C.sizeof(binding)}, "{ctype}");')
            for field, attribute in fields:
                offset = getattr(binding, attribute).offset
                source.append(f'_Static_assert(offsetof(struct {ctype},{field}) == {offset}, "{field}");')
        header = Path('/usr/include/openvr/openvr_capi.h').read_text()
        for interface, version, slots in (
            ('System', '026', ((30,'PollNextEvent'), (47,'AcknowledgeQuit_Exiting'))),
            ('Compositor', '029', ((1,'GetTrackingSpace'), (4,'GetLastPoseForTrackedDeviceIndex'))),
            ('Overlay', '028', ((48,'PollNextOverlayEvent'), (50,'SetOverlayInputMethod'), (52,'SetOverlayMouseScale'),
                         (53,'ComputeOverlayIntersection'), (62,'SetOverlayRaw'), (67,'CreateDashboardOverlay'),
                         (68,'IsDashboardVisible'), (72,'ShowDashboard'))),
        ):
            # The runtime explicitly asks for IVROverlay_028. The 029 header
            # inserted two entries. Check the insertions and all shifted slots
            # without changing the table used for a 028 runtime.
            if interface == 'Overlay' and '"IVROverlay_029"' in header:
                slots = ((48, 'WaitLatchSync'), (68, 'GetOverlayLatchedTexture')) + tuple(
                    (i + 1 + (i >= 67), name) for i, name in slots)
            elif f'"IVR{interface}_{version}"' not in header:
                continue  # An unrelated revision cannot validate these slots.
            for index, member in slots:
                source.append(f'_Static_assert(offsetof(struct VR_IVR{interface}_FnTable,{member}) == '
                              f'{index} * sizeof(void *), "{member}");')
        check = subprocess.run([cc,'-std=c11','-x','c','-fsyntax-only','-'],input='\n'.join(source),
                               capture_output=True,text=True)
        self.assertEqual(check.returncode,0,check.stderr)

    def test_bound_functions_create_both_handles_poll_mouse_and_release(self):
        methods = {}
        def bind(name,index,ret,*params):
            fn = Mock(return_value=0)
            methods[(name,index)] = fn
            if name == b'IVROverlay_028' and index == 67:
                def create(key,title,main,thumb):
                    self.assertEqual((key,title),(dashboard.KEY,dashboard.TITLE))
                    main._obj.value = 99
                    thumb._obj.value = 100
                    return 0
                fn.side_effect = create
            return fn
        vr = Mock()
        vr.function.side_effect = bind
        with ExitStack() as stack:
            ov = dashboard.DashboardOverlay(vr,stack)
            methods[(b'IVROverlay_028',22)].assert_called_once_with(ov.handle, 2.5)
            raw=methods[(b'IVROverlay_028',62)]
            ov.texture(dashboard._render('thumbnail'), thumbnail=True)
            ov.texture(dashboard._render('landing','Last calibration: 8 minutes ago'))
            self.assertEqual([c.args[0].value for c in raw.call_args_list],[100,99])
            self.assertEqual(raw.call_args.args[2:],(720,486,4))
            reports = iter((301,302,503))
            def events(handle,pointer,size):
                self.assertEqual(size, 60)
                kind = next(reports,None)
                if kind is None:return False
                event = pointer._obj
                event.kind = kind
                mouse = dashboard._Mouse(70.,170.,1,0)
                C.memmove(C.addressof(event)+12,C.byref(mouse),C.sizeof(mouse))
                return True
            methods[(b'IVROverlay_028',48)].side_effect = events
            self.assertEqual(list(ov.events()),[('down',(70,316),0),('up',(70,316),0),('hidden',None)])
        self.assertEqual([c.args[0].value for c in methods[(b'IVROverlay_028',3)].call_args_list], [99])

    def test_evaluation_uses_projected_scene_centers_and_rectangular_child_hits(self):
        scale = dashboard.HEIGHT / 100
        expected = [(174.834,178.848), (270.09,121.986), (375.066,141.912), (481.5,102.06),
                    (546.624,194.886), (554.4,325.134), (449.91,373.734), (285.156,333.882),
                    (182.124,371.304)]
        for i, (cx, cy) in enumerate(expected):
            with self.subTest(target=i):
                for actual, projected in zip(dashboard.TARGETS[i], (cx, cy)):
                    self.assertAlmostEqual(actual, projected)
                for dx, dy in ((0,0), (7.19,7.19), (-7.19,7.19), (7.19,-7.19), (-7.19,-7.19)):
                    self.assertEqual(dashboard._evaluation_target((cx+dx*scale, cy+dy*scale)), i)
                for dx, dy in ((7.21,0), (-7.21,0), (0,7.21), (0,-7.21)):
                    self.assertIsNone(dashboard._evaluation_target((cx+dx*scale, cy+dy*scale)))

    def test_evaluation_renders_smaller_visible_dots_inside_the_hit_regions(self):
        import numpy as np
        normal = dashboard._render('evaluation')
        highlight = dashboard._render('evaluation', target=6)
        cx, cy = (round(v) for v in dashboard.TARGETS[6])
        self.assertEqual(tuple(normal[cy,cx]), (60,73,92,255))
        self.assertEqual(tuple(highlight[cy,cx]), (86,217,246,255))
        self.assertEqual(dashboard._evaluation_target((cx+24,cy+24)), 6)
        self.assertTrue(np.array_equal(normal[cy+24,cx+24], highlight[cy+24,cx+24]))
        ys, xs = np.where((normal != highlight).any(axis=2))
        self.assertLessEqual(max(abs(xs-cx)), 11)
        self.assertLessEqual(max(abs(ys-cy)), 11)

    def test_intersection_uv_gives_same_top_origin_row_as_original_screen_raycast(self):
        overlay = object.__new__(dashboard.DashboardOverlay)
        overlay.handle = 9
        def pose(_index, output, _game):
            output._obj.valid = output._obj.connected = True
            return 0
        overlay.pose = pose
        overlay.tracking_space = lambda: 1
        uv = [.25, .125]
        def intersection(_handle, _ray, hit):
            hit._obj.uv[:] = uv
            return True
        overlay.intersection = intersection
        with patch.object(dashboard, 'gaze_ray', return_value=dashboard._Ray()):
            self.assertEqual(overlay.gaze(None), (.25*720,.125*486))
            uv[:] = [0.,1.]
            self.assertEqual(overlay.gaze(None), (0.,486.))
            for outside in ((-0.1,.5), (.5,1.1), (.5,float('nan'))):
                uv[:] = outside
                self.assertIsNone(overlay.gaze(None))

    def test_hover_survives_no_intersection_until_ray_hits_blank_or_another_target(self):
        overlay, sdk = Mock(), Mock()
        click_test = [('down',(410,265)),('up',(410,265))]
        overlay.events.side_effect = [click_test, [], [], [], [], [('quit',None)]]
        overlay.visible.return_value = True
        sdk.start.return_value = 0
        sdk.gaze.side_effect = [dashboard.TARGETS[3], None, dashboard.TARGETS[1], (0.,0.), None]
        with patch.object(dashboard, '_render', side_effect=lambda *args, **kwargs:args):
            dashboard.run(overlay,sdk,switch=Mock(poll=lambda: True),history=lambda:None,sleep=lambda _:None)
        self.assertEqual([c.args[0][2] for c in overlay.texture.call_args_list[1:]], [3,1,None])

    def test_sdk_int32_error_survives_from_native_launcher_to_dashboard(self):
        from sranipal_linux.calibration_log import report_dashboard_finish

        for status, finish, page, detail in (
                (0, None, 'evaluation', ''), (0, True, 'evaluation', ''),
                (0, False, 'landing', ''), (-2, False, 'landing', 'Calibration ended (SDK -2).'),
                (2002, None, 'landing', 'Calibration ended (SDK 2002).')):
            with self.subTest(status=status, finish=finish):
                frames=[]
                class SimulatedOverlay:
                    def __init__(self):self.calls=0;self.reopened=False
                    def texture(self, frame, **kwargs):frames.append(frame)
                    def events(self):
                        self.calls += 1
                        if self.calls == 1:return [('down',(80,265)),('up',(80,265))]
                        if self.reopened:return [('quit',None)]
                        self.assert_guard()
                        return []
                    def assert_guard(self):
                        if self.calls>1000:raise AssertionError('dashboard did not complete')
                    def visible(self):return self.calls==1 or self.reopened
                    def show(self,key):self.reopened=True
                    def quit(self):pass
                overlay = SimulatedOverlay()
                sdk=Mock()
                sdk.start.return_value=0
                def calibrate():
                    if finish is not None:
                        report_dashboard_finish(finish)
                    return status
                sdk.calibrate.side_effect = calibrate
                sdk.gaze.return_value=None
                with patch.object(dashboard,'_render',side_effect=lambda *args, **kwargs:args):
                    dashboard.run(overlay,sdk,switch=Mock(poll=lambda: True),history=lambda:None,sleep=lambda _:time.sleep(.001))
                self.assertEqual(frames[-1], (page, detail, None, True))
                if finish is False:
                    self.assertNotIn('evaluation', [frame[0] for frame in frames])
                    sdk.stop.assert_called()
                sdk.calibrate.assert_called_once()
                sdk.start.assert_called_once()

    @unittest.skipUnless(os.environ.get('SRANIPAL_TEST_LIBRARY'), 'Native library required')
    def test_real_sdk_uses_sibling_presenter_and_preserves_full_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            program = root/'sranipal-linux-calibrate-vr'
            program.write_text(f'#!{sys.executable}\nimport os,struct,sys\n'
                               "fd=int(sys.argv[2].split('=',1)[1])\n"
                               "code=int(os.environ['SR_DASHBOARD_TEST_RESULT'])\n"
                               "os.pwrite(fd,struct.pack('<i',code),0)\n"
                               "raise SystemExit(code & 255)\n")
            program.chmod(0o700)
            sdk = dashboard.EyeSDK(os.environ['SRANIPAL_TEST_LIBRARY'])
            with patch.dict(os.environ, XDG_RUNTIME_DIR=directory, SRANIPAL_LINUX_EYE_ENABLED='1',
                            PATH=str(root)+os.pathsep+os.environ.get('PATH','')):
                os.environ.pop('SRANIPAL_LINUX_CALIBRATION_PROGRAM',None)
                for code in (0, -2, 2002):
                    os.environ['SR_DASHBOARD_TEST_RESULT'] = str(code)
                    self.assertEqual(sdk.calibrate(),code)

    def test_native_sdk_api_returns_signed_32_bit_status_and_releases_initialized_eye(self):
        api=Mock()
        api.Initial.return_value=0
        api.LaunchEyeCalibration.return_value=-2
        with patch.object(dashboard.C,'CDLL',return_value=api):
            sdk=dashboard.EyeSDK('test')
        self.assertEqual(api.LaunchEyeCalibration.restype,C.c_int32)
        self.assertEqual(sdk.start(),0)
        self.assertEqual(sdk.start(),0)
        self.assertEqual(sdk.calibrate(),-2)
        sdk.stop();sdk.stop()
        api.Initial.assert_called_once_with(2,None)
        api.Release.assert_called_once_with(2)
        api.LaunchEyeCalibration.assert_called_once_with(None)
