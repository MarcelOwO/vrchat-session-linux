import math
import struct
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

import numpy as np

from sranipal_linux.calibration_dashboard import HEIGHT, WIDTH
from sranipal_linux.frames import SingleEye, Vector3
from sranipal_linux.openxr_dashboard import OpenXRDashboardOverlay
from sranipal_linux.openxr_overlay_transport import OpenXROverlayError


IDLE = (0, 0, -1, -1)


def records(event=IDLE, left=IDLE, right=IDLE):
    return b''.join(struct.pack('<IIff', *record) for record in (event, left, right))


class Transport:
    def __init__(self, fail_at=None):
        self.commands = []
        self.handle = 0
        self.reply = records()
        self.closed = 0
        self.fail_at = fail_at

    def close(self):
        self.closed += 1

    def check_alive(self):
        if self.closed:
            raise OpenXROverlayError('renderer stopped')

    def request(self, op, handle=0, payload=b''):
        self.check_alive()
        self.commands.append((op, handle, payload))
        if op == self.fail_at:
            raise OpenXROverlayError('renderer error')
        if op == 1:
            self.handle += 1
            return struct.pack('<I', self.handle)
        return self.reply if op == 10 else b''


class OpenXRDashboardTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.transport = Transport()
        self.factory = self.stack.enter_context(patch('sranipal_linux.openxr_dashboard.OpenXROverlayTransport',
                                                      return_value=self.transport))
        self.stack.enter_context(patch('sranipal_linux.openxr_dashboard._helper_command',
                                      return_value=['/custom path/helper']))
        self.frame = np.zeros((HEIGHT, WIDTH, 4), np.uint8)
        self.frame[0, 0] = (25, 76, 232, 255)

    def test_agreement_layer_order_visibility_and_unchanged_uploaded_image(self):
        callback = Mock()
        overlay = OpenXRDashboardOverlay(self.stack, agreement=True, show_dashboard=callback)
        self.factory.assert_called_once_with(['/custom path/helper', '--interactive'])
        self.assertFalse(overlay.visible())
        self.assertIn((7, 1, struct.pack('<II4B', 1, 1, 0, 0, 0, 191)), self.transport.commands)
        self.assertIn((4, 2, struct.pack('<3f', 0, -.2, -.8)), self.transport.commands)
        self.assertEqual([c[1] for c in self.transport.commands if c[0] == 7], [1, 3, 4])
        self.assertEqual(list(overlay.events()), [])
        overlay.texture(self.frame[:128, :128], thumbnail=True)
        self.assertFalse(overlay.visible())
        self.transport.commands.clear()
        overlay.texture(self.frame)
        self.assertEqual(self.transport.commands, [(7, 2, struct.pack('<II', WIDTH, HEIGHT) + self.frame.tobytes()),
                                                   (5, 1, b''), (5, 2, b'')])
        self.assertTrue(overlay.visible())
        overlay.hide()
        overlay.texture(self.frame)
        self.assertFalse(overlay.visible())
        self.assertEqual(self.transport.commands[-2:], [(6, 2, b''), (6, 1, b'')])
        overlay.show()
        self.assertTrue(overlay.visible())
        overlay.show_dashboard()
        callback.assert_called_once_with()
        overlay.quit()
        self.stack.close()
        self.assertEqual(self.transport.closed, 1)

    def test_uploads_only_changed_pixels_and_leaves_the_cursor_centre_transparent(self):
        overlay = OpenXRDashboardOverlay(self.stack)
        rings = [payload for op, _, payload in self.transport.commands if op == 7]
        self.assertEqual(len(rings), 2)
        for ring in rings:
            self.assertEqual(struct.unpack_from('<II', ring), (17, 17))
            pixels = np.frombuffer(ring, np.uint8, offset=8).reshape((17, 17, 4))
            self.assertEqual(pixels[8, 8, 3], 0)
            self.assertEqual(pixels[8, 14, 3], 255)
        self.assertNotEqual(rings[0], rings[1])
        self.transport.commands.clear()
        overlay.texture(self.frame)
        overlay.texture(self.frame.copy())
        self.frame[0, 0, 2] += 1
        overlay.texture(self.frame)
        self.assertEqual([op for op, _, _ in self.transport.commands], [7, 5, 7])
        self.assertEqual(self.transport.commands[-1][2][8:12], bytes((25, 76, 233, 255)))

    def test_hidden_or_cancelled_press_cannot_be_completed_after_focus_returns(self):
        overlay = OpenXRDashboardOverlay(self.stack)
        overlay.texture(self.frame)
        for cancelled_by in ('hide', 'focus'):
            with self.subTest(cancelled_by=cancelled_by):
                self.transport.reply = records((1, 0, 20, 30), left=(1, 1, 20, 30))
                self.assertEqual(list(overlay.events()), [('down', (20, 30), 0)])
                if cancelled_by == 'hide':
                    overlay.hide()
                else:
                    self.transport.reply = records((3, 0, -1, -1))
                self.assertEqual(list(overlay.events()), [('cancel', None, 0)])
                overlay.show()
                self.transport.reply = records((2, 0, 20, 30), left=(1, 0, 20, 30))
                self.assertEqual(list(overlay.events()), [])

    def test_two_controller_rings_and_independent_edges(self):
        overlay = OpenXRDashboardOverlay(self.stack)
        overlay.texture(self.frame)
        self.transport.commands.clear()
        self.transport.reply = records(left=(1, 1, WIDTH/2, HEIGHT/2), right=(1, 0, 500, 300))
        self.assertEqual(list(overlay.events()), [])  # held trigger at activation
        self.assertEqual([(op, h) for op, h, _ in self.transport.commands],
                         [(10, 1), (4, 2), (5, 2), (4, 3), (5, 3)])
        self.assertEqual(self.transport.commands[1][2], struct.pack('<3f', 0, 0, -1.999))
        self.transport.commands.clear()
        self.transport.reply = records(left=(1, 1, WIDTH/2 + .2, HEIGHT/2 + .3), right=(1, 0, 500.25, 300.5))
        self.assertEqual(list(overlay.events()), [])
        self.assertEqual(self.transport.commands, [(10, 1, b'')])
        self.transport.reply = records((1, 1, 500, 300), right=(1, 1, 500, 300))
        self.transport.commands.clear()
        self.assertEqual(list(overlay.events()), [('down', (500, 300), 1)])
        self.assertEqual(self.transport.commands, [(10, 1, b''), (6, 2, b'')])
        self.transport.reply = records((2, 1, 500, 300), right=(1, 0, 500, 300))
        self.assertEqual(list(overlay.events()), [('up', (500, 300), 1)])
        self.transport.reply = records((2, 1, -1, -1), right=(1, 0, -1, -1))
        self.assertEqual(list(overlay.events()), [('cancel', None, 1)])
        self.assertEqual(self.transport.commands[-1], (6, 3, b''))
        self.transport.reply = records((3, 0, -1, -1))
        self.assertEqual(list(overlay.events()), [('cancel', None, 0)])

    def test_gaze_hits_view_relative_panel_in_top_origin_pixels(self):
        overlay = OpenXRDashboardOverlay(self.stack)
        eye = SingleEye(validity=2, origin_mm=Vector3(0, 0, 0), direction=Vector3(0, 0, 1))
        self.assertIsNone(overlay.gaze(eye))
        overlay.texture(self.frame)
        self.assertEqual(overlay.gaze(eye), (WIDTH/2, HEIGHT/2))
        eye.origin_mm = Vector3(125, 25, 0)
        eye.direction = Vector3(-.1, .05, 1)
        x, y = overlay.gaze(eye)
        self.assertAlmostEqual(x, WIDTH/2 + .325 * WIDTH/2.5, places=4)
        self.assertAlmostEqual(y, HEIGHT/2 - .125 * WIDTH/2.5, places=4)
        for direction in [Vector3(0, 0, -1), Vector3(1, 0, 0), Vector3(8, 0, 1)]:
            eye.direction = direction
            self.assertIsNone(overlay.gaze(eye))
        eye.validity = 0
        self.assertIsNone(overlay.gaze(eye))
        overlay.hide()
        eye.validity, eye.direction = 2, Vector3(0, 0, 1)
        self.assertIsNone(overlay.gaze(eye))

    def test_agreement_gaze_uses_the_rendered_panel_offset(self):
        overlay = OpenXRDashboardOverlay(self.stack, agreement=True)
        overlay.texture(self.frame)
        eye = SingleEye(validity=2, direction=Vector3(0., -.25, 1.))
        x, y = overlay.gaze(eye)
        self.assertAlmostEqual(x, WIDTH/2)
        self.assertAlmostEqual(y, HEIGHT/2)
        eye.direction = Vector3(0., 0., 1.)
        self.assertAlmostEqual(overlay.gaze(eye)[1], HEIGHT/2 - .2 * WIDTH / .8)
        eye.origin_mm = Vector3(0., 0., 1000.)
        self.assertIsNone(overlay.gaze(eye))

    def test_protocol_or_startup_failures_cannot_activate_inputs(self):
        self.transport.fail_at = 3
        with self.assertRaisesRegex(OpenXROverlayError, 'renderer error'):
            OpenXRDashboardOverlay(self.stack, agreement=True)
        self.assertEqual(self.transport.closed, 1)
        self.transport = Transport()
        self.factory.return_value = self.transport
        overlay = OpenXRDashboardOverlay(self.stack)
        with self.assertRaises(ValueError):
            overlay.texture(self.frame[:, ::-1])
        overlay.texture(self.frame)
        for response in (b'', b'bad', records((1, 2, 3, 4)), records((1, 0, -1, -1)),
                         records((2, 0, WIDTH, 0)), records((1, 0, 0, HEIGHT)),
                         records((5, 0, 2, 2)), records(left=(1, 0, math.nan, 0)),
                         records(right=(1, 0, WIDTH + 1, HEIGHT + 1))):
            self.transport.reply = response
            with self.assertRaises(OpenXROverlayError):
                list(overlay.events())


if __name__ == '__main__':
    unittest.main()
