"""Controller-selectable dashboard and agreement panels in an owned OpenXR overlay session."""
import math
import struct

from .calibration_dashboard import HEIGHT, OVERLAY_WIDTH_METERS, WIDTH
from .dashboard_gaze import dashboard_local_ray
from .openxr_overlay_transport import OpenXROverlayError, OpenXROverlayTransport, _helper_command


_RECORD = struct.Struct('<IIff')
_POSITION = struct.Struct('<3f')
_IMAGE = struct.Struct('<II')
_CURSOR_SIZE = 17


def _cursor_image(hand):
    """The clear centre leaves the exact controller hit point visible."""
    color = (110, 220, 255, 255) if hand == 0 else (255, 210, 110, 255)
    pixels = bytearray(_IMAGE.pack(_CURSOR_SIZE, _CURSOR_SIZE))
    for y in range(-8, 9):
        for x in range(-8, 9):
            radius = x*x + y*y
            if 24 <= radius <= 44:
                pixels.extend(color)
            elif 16 <= radius <= 57:
                pixels.extend((10, 13, 16, 255))
            else:
                pixels.extend((0, 0, 0, 0))
    return bytes(pixels)


def _on_panel(x, y):
    return 0 <= x < WIDTH and 0 <= y < HEIGHT


class OpenXRDashboardOverlay:
    def __init__(self, cleanup, *, agreement=False, show_dashboard=None):
        self._show_dashboard = show_dashboard
        self._position = (0., -.2, -.8) if agreement else (0., 0., -2.)
        self._meters = .8 if agreement else OVERLAY_WIDTH_METERS
        self._want_visible = True
        self._pixels = None
        self._visible = False
        self._closed = False
        self._backdrop = None
        self._cursor_points = [None, None]
        self._cursors = []
        self._pressed = set()
        self._cancelled_on_hide = set()
        self._transport = OpenXROverlayTransport([*_helper_command(None), '--interactive'])
        cleanup.callback(self.quit)
        try:
            # The helper submits layers in creation order. Scale the background
            # and its distance equally to fit the helper's 10 m width limit.
            if agreement:
                self._backdrop = self._quad(10., (0., 0., -3.5 / 3))
                self._transport.request(7, self._backdrop, _IMAGE.pack(1, 1) + bytes((0, 0, 0, 191)))
            self._panel = self._quad(self._meters, self._position)
            for hand in range(2):
                handle = self._quad(self._meters * _CURSOR_SIZE / WIDTH, self._position)
                self._transport.request(7, handle, _cursor_image(hand))
                self._cursors.append(handle)
        except BaseException as error:
            try:
                self.quit()
            except OpenXROverlayError as cleanup_error:
                error.add_note(f'OpenXR dashboard cleanup failed: {cleanup_error}')
            raise

    def _quad(self, width, position):
        handle, = struct.unpack('<I', self._transport.request(1))
        if not handle:
            raise OpenXROverlayError('OpenXR returned an empty dashboard overlay handle')
        self._transport.request(3, handle, struct.pack('<f', width))
        self._transport.request(4, handle, _POSITION.pack(*position))
        return handle

    def texture(self, rgba, *, thumbnail=False):
        if thumbnail:
            return  # OpenXR overlay sessions have no system dashboard thumbnail.
        image = memoryview(rgba)
        if image.shape != (HEIGHT, WIDTH, 4) or image.format != 'B' or not image.c_contiguous:
            raise ValueError('Dashboard texture must be a contiguous dashboard-sized RGBA8 image')
        # The caller may repaint the same mutable array, so compare pixel contents.
        pixels = image.tobytes()
        if self._pixels != pixels:
            self._transport.request(7, self._panel, _IMAGE.pack(WIDTH, HEIGHT) + pixels)
            self._pixels = pixels
        if self._want_visible:
            self.show()

    def visible(self):
        if self._closed:
            return False
        self._transport.check_alive()
        return self._visible

    def show(self, key=None):
        self._want_visible = True
        if self._pixels is not None and not self._visible:
            if self._backdrop is not None:
                self._transport.request(5, self._backdrop)
            self._transport.request(5, self._panel)
            self._visible = True

    def hide(self):
        self._want_visible = False
        if self._visible:
            self._cancelled_on_hide.update(self._pressed)
            self._pressed.clear()
            for hand in range(2):
                self._cursor(hand, None)
            self._transport.request(6, self._panel)
            if self._backdrop is not None:
                self._transport.request(6, self._backdrop)
            self._visible = False

    def quit(self):
        if not self._closed:
            self._closed = True
            self._visible = False
            self._transport.close()  # The helper releases every layer in its session.

    def show_dashboard(self):
        if self._show_dashboard is not None:
            self._show_dashboard()

    def _cursor(self, hand, point):
        # Keep hit tests subpixel accurate but send at most one cursor move
        # per displayed pixel. Each transform is a helper round trip.
        pixel = None if point is None else tuple(int(value) for value in point)
        previous = self._cursor_points[hand]
        if pixel == previous:
            return
        handle = self._cursors[hand]
        if point is None:
            self._transport.request(6, handle)
        else:
            px, py = point
            cx, cy, z = self._position
            pixel_size = self._meters / WIDTH
            x = cx + (px - WIDTH/2) * pixel_size
            y = cy - (py - HEIGHT/2) * pixel_size
            # Keep the ring on the same view-space ray, just in front of the panel.
            scale = (z + .001) / z
            self._transport.request(4, handle, _POSITION.pack(x * scale, y * scale, z + .001))
            if previous is None:
                self._transport.request(5, handle)
        self._cursor_points[hand] = pixel

    def events(self):
        for hand in sorted(self._cancelled_on_hide):
            self._cancelled_on_hide.remove(hand)
            yield 'cancel', None, hand
        if not self.visible():
            return
        reply = self._transport.request(10, self._panel)
        if len(reply) != 3 * _RECORD.size:
            raise OpenXROverlayError('Invalid OpenXR dashboard pointer record count')
        records = _RECORD.iter_unpack(reply)
        (kind, hand, x, y), *snapshots = records
        if kind > 3 or hand > 1 or not all(map(math.isfinite, (x, y))):
            raise OpenXROverlayError('Invalid OpenXR dashboard pointer event')
        hit = _on_panel(x, y)
        if ((kind == 1 and not hit) or
                (kind == 2 and not hit and (x, y) != (-1., -1.))):
            raise OpenXROverlayError('Invalid OpenXR dashboard button coordinates')
        for active, pressed, px, py in snapshots:
            if (active > 1 or pressed > 1 or not all(map(math.isfinite, (px, py))) or
                    (active and not _on_panel(px, py) and (px, py) != (-1., -1.))):
                raise OpenXROverlayError('Invalid OpenXR controller state')
        for index, (active, _, px, py) in enumerate(snapshots):
            self._cursor(index, (px, py) if active and _on_panel(px, py) else None)
        if kind == 3 or (kind == 2 and not hit):
            self._pressed.discard(hand)
            yield 'cancel', None, hand
        elif kind == 1 and hand not in self._pressed:
            self._pressed.add(hand)
            yield 'down', (x, y), hand
        elif kind == 2 and hand in self._pressed:
            self._pressed.remove(hand)
            yield 'up', (x, y), hand

    def gaze(self, eye):
        if not self._visible:
            return None
        ray = dashboard_local_ray(eye)
        if ray is None:
            return None
        (ox, oy, oz), (dx, dy, dz) = ray
        cx, cy, z = self._position
        if dz >= -1e-6:
            return None
        distance = (z - oz) / dz
        if distance < 0:
            return None
        pixels_per_meter = WIDTH / self._meters
        x = WIDTH / 2 + (ox + distance*dx - cx) * pixels_per_meter
        y = HEIGHT / 2 - (oy + distance*dy - cy) * pixels_per_meter
        return (x, y) if _on_panel(x, y) else None
