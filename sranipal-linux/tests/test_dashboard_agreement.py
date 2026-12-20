from contextlib import ExitStack
import ctypes as C
import math
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, call

import numpy as np

from sranipal_linux import calibration_dashboard as dashboard
from sranipal_linux import dashboard_agreement_overlay as overlay
from sranipal_linux import dashboard_settings_view as view


def center(box):
    left, top, right, bottom = box
    return (left + right) / 2, (top + bottom) / 2


class SettingsViewTests(unittest.TestCase):
    def test_visible_actions_and_hit_regions_match_the_selected_page(self):
        self.assertIsNone(view.settings_action('landing', None))
        self.assertEqual(view.settings_action('landing', center(view.TOGGLE)), 'toggle')
        for action, box in (('consent', view.CONSENT), ('open-link', view.LEARN_MORE),
                            ('later', view.LATER), ('calibrate', view.CALIBRATE_NOW)):
            with self.subTest(action=action):
                expected = None if action == 'calibrate' else action
                self.assertEqual(view.settings_action('agreement', center(box)), expected)
                self.assertEqual(view.settings_action('agreement', box[:2], checked=True), action)
                self.assertIsNone(view.settings_action('agreement', box[2:], checked=True))
        self.assertIsNone(view.settings_action('evaluation', center(view.TOGGLE)))

    def test_switch_checkbox_and_unavailable_actions_are_drawn_differently(self):
        def region(array, box):
            left, top, right, bottom = box
            return array[top:bottom, left:right]

        for page, changed, same in (
            ('landing', (view.TOGGLE, view.LANDING_CALIBRATE, view.LANDING_TEST), ()),
            ('agreement', (view.CONSENT, view.CALIBRATE_NOW), (view.LATER, view.LEARN_MORE)),
        ):
            with self.subTest(page=page):
                blank = np.zeros((dashboard.HEIGHT, dashboard.WIDTH, 4), dtype=np.uint8)
                off = view.render_settings(blank.copy(), page)
                on = view.render_settings(blank.copy(), page, checked=True)
                for box in changed:
                    self.assertFalse(np.array_equal(region(off, box), region(on, box)))
                for box in same:
                    self.assertTrue(np.array_equal(region(off, box), region(on, box)))


class PlacementTests(unittest.TestCase):
    def test_center_and_deadband_then_timed_quartic_recenter(self):
        follow = overlay._PromptPlacement()
        head = overlay._matrix((1., 1.8, 0.), 0.)
        m = follow.update(head.m, 1, 100.).m
        self.assertAlmostEqual(m[0][3], 1.)
        self.assertAlmostEqual(m[1][3], 1.6, places=6)
        self.assertAlmostEqual(m[2][3], -.8)
        small = overlay._matrix((1., 1.8, 0.), math.radians(25))
        self.assertEqual(follow.update(small.m, 1, 101.).m[0][3], 1.)
        turned = overlay._matrix((1., 1.8, 0.), math.pi / 2)
        self.assertEqual(follow.update(turned.m, 1, 102.).m[0][3], 1.)
        for dt, weight in ((.25, .03125), (.5, .5), (.75, .96875), (1., 1.)):
            with self.subTest(dt=dt):
                m = follow.update(turned.m, 1, 102. + dt).m
                self.assertAlmostEqual(m[0][3], 1. - .8 * weight, places=6)
                self.assertAlmostEqual(m[2][3], -.8 * (1. - weight), places=6)
                self.assertAlmostEqual(m[0][0], math.cos(math.pi / 2 * weight), places=6)

    def test_range_retarget_and_tracking_space_change(self):
        follow = overlay._PromptPlacement()
        head = overlay._matrix((0., 1., 0.), 0.)
        follow.update(head.m, 0, 0.)
        far = overlay._matrix((0., 1., .4), 0.)
        follow.update(far.m, 0, 1.)
        self.assertAlmostEqual(follow.update(far.m, 0, 2.).m[2][3], -.4)
        near = overlay._matrix((0., 1., -.3), 0.)
        follow.update(near.m, 0, 3.)
        self.assertAlmostEqual(follow.update(near.m, 0, 4.).m[2][3], -1.1, places=6)
        self.assertAlmostEqual(follow.update(head.m, 1, 4.1).m[2][3], -.8)
        head.m[0][2] = head.m[2][2] = 0.
        self.assertIsNone(follow.update(head.m, 1, 5.))


class AgreementOverlayTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.methods = {}
        self.handles = iter((91, 92))
        self.create = Mock(side_effect=self.create_handle)
        self.vr = Mock()
        self.vr.function.side_effect = self.bind

    def create_handle(self, key, title, out):
        out._obj.value = next(self.handles)
        return 0

    def bind(self, name, index, restype, *args):
        method = self.create if (name, index) == (b'IVROverlay_028', 1) else Mock(return_value=0)
        self.methods[name, index] = method
        return method

    def ov(self, index):
        return self.methods[b'IVROverlay_028', index]

    def test_real_overlay_creation_system_laser_pose_mouse_and_teardown(self):
        app = overlay.AgreementOverlay(self.vr, self.stack)
        self.assertEqual([c.args[0] for c in self.create.call_args_list],
                         [overlay.PROMPT_KEY, overlay.BACKGROUND_KEY])
        self.ov(22).assert_has_calls([call(app.handle, .8), call(app.background, 30.)])
        self.ov(11).assert_has_calls([
            call(app.handle, 1 << 15, True), call(app.background, 1 << 15, True),
            call(app.handle, 1 << 16, True)])
        self.ov(50).assert_called_once_with(app.handle, 1)
        self.ov(16).assert_called_once_with(app.background, .75)
        self.assertEqual(self.ov(35).call_args.args[2]._obj.m[2][3], -3.5)
        self.assertEqual(tuple(self.ov(62).call_args.args[1]), (0, 0, 0, 255))
        self.assertEqual(tuple(self.ov(52).call_args.args[1]._obj), (720., 486.))
        self.assertEqual(list(app.events()), [])
        app.texture(np.zeros((486, 720, 4), dtype=np.uint8))
        self.assertEqual(list(app.events()), [])  # Tracking has yet to supply a pose.
        self.ov(43).assert_not_called()

        def pose(device, out, game_pose):
            out._obj.valid = out._obj.connected = True
            out._obj.matrix = overlay._matrix((1., 1.8, 0.), 0.)
            return 0
        self.methods[b'IVRCompositor_029', 4].side_effect = pose
        self.methods[b'IVRCompositor_029', 1].return_value = 1
        samples = iter(((301, 2), (301, 1), (302, 1), (503, 0)))

        def poll(handle, pointer, size):
            item = next(samples, None)
            if item is None:
                return False
            pointer._obj.kind, button = item
            left, top = center(view.CONSENT)
            mouse = dashboard._Mouse(left, dashboard.HEIGHT - top, button, 0)
            C.memmove(pointer._obj.data, C.byref(mouse), C.sizeof(mouse))
            return True
        self.ov(48).side_effect = poll
        self.assertEqual(list(app.events()), [('down', center(view.CONSENT), 0), ('up', center(view.CONSENT), 0)])
        absolute = self.ov(33).call_args.args
        self.assertEqual(absolute[:2], (app.handle, 1))
        self.assertAlmostEqual(absolute[2]._obj.m[1][3], 1.6, places=6)
        self.assertEqual(list(app.events()), [])
        self.assertEqual(self.ov(43).call_args_list, [call(app.handle), call(app.background)])
        app.show_dashboard()
        self.ov(72).assert_called_once_with(dashboard.KEY)

        def quit_event(pointer, size):
            pointer._obj.kind = 700
            return True
        self.methods[b'IVRSystem_026', 30].side_effect = quit_event
        self.assertEqual(list(app.events()), [('quit', None)])
        app.quit()
        self.methods[b'IVRSystem_026', 47].assert_called_once()
        self.stack.close()
        self.assertEqual(self.ov(3).call_args_list, [call(app.background), call(app.handle)])

    def test_key_conflict_destroys_only_successfully_acquired_handles(self):
        def conflict(key, title, out):
            if key == overlay.BACKGROUND_KEY:
                return 17
            return self.create_handle(key, title, out)
        self.create.side_effect = conflict
        with self.assertRaisesRegex(RuntimeError, 'CreateOverlay.*17'):
            with self.stack:
                overlay.AgreementOverlay(self.vr, self.stack)
        self.assertEqual([c.args[0].value for c in self.ov(3).call_args_list], [91])

    def test_new_overlay_slots_match_installed_c_header(self):
        cc = shutil.which('cc')
        if not cc or not Path('/usr/include/openvr/openvr_capi.h').is_file():
            self.skipTest('OpenVR development headers and C compiler required')
        source = ['#include <stddef.h>', '#include <openvr/openvr_capi.h>']
        for slot, member in ((1, 'CreateOverlay'), (3, 'DestroyOverlay'), (11, 'SetOverlayFlag'),
                             (16, 'SetOverlayAlpha'), (22, 'SetOverlayWidthInMeters'),
                             (33, 'SetOverlayTransformAbsolute'), (35, 'SetOverlayTransformTrackedDeviceRelative'),
                             (43, 'ShowOverlay')):
            source.append(f'_Static_assert(offsetof(struct VR_IVROverlay_FnTable, {member}) == '
                          f'{slot} * sizeof(void *), "{member}");')
        for flag, value in (('VisibleInDashboard', overlay.VISIBLE_IN_DASHBOARD),
                            ('MakeOverlaysInteractiveIfVisible', overlay.SYSTEM_LASER_WHEN_VISIBLE)):
            source.append(f'_Static_assert(VROverlayFlags_{flag} == {value}, "{flag}");')
        proc = subprocess.run([cc, '-std=c11', '-x', 'c', '-fsyntax-only', '-'], input='\n'.join(source),
                              text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
