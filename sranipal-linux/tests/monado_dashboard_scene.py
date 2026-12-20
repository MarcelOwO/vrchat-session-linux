"""Drive the production consent page with Monado's isolated Remote HMD and Index controllers."""
import contextlib
import hashlib
import json
import os
import re
from pathlib import Path
import socket
import struct
import subprocess
import time

import numpy as np

from monado_overlay_scene import BUILD, HELPER, client_states, framebuffer, primary_state, service, wait_for
from sranipal_linux.calibration_dashboard import HEIGHT, WIDTH
from sranipal_linux.dashboard_locale import dashboard_locale, steam_locale
from sranipal_linux.dashboard_settings import EyeSettings
from sranipal_linux.dashboard_settings_view import CONSENT, LATER, render_settings
from sranipal_linux.eye_agreement import run_agreement
from sranipal_linux.openxr_dashboard import OpenXRDashboardOverlay


def center(box):
    return (box[0]+box[2])/2, (box[1]+box[3])/2


class RemoteControllers:
    """Monado r_interface.h, mndrmt3. Preserve the driver's HMD and untouched fields."""
    def __init__(self, connection):
        self.socket = connection
        # Server sends two complete r_remote_data structures, reset then latest.
        reader = self.socket.makefile('rb')
        try:
            reset, current = reader.read(376), reader.read(376)
        finally:
            reader.close()
        if (len(current) != 376 or reset[:8] != b'mndrmt3\0' or current[:8] != b'mndrmt3\0'
                or struct.unpack_from('<4f', reset, 104) != (0., 0., 0., 1.)
                or struct.unpack_from('<4f', reset, 136) != (0., 0., 0., 1.)):
            raise RuntimeError('Expected the little-endian mndrmt3 Remote HMD fixture')
        self.packet = bytearray(current)
        self.head = struct.unpack_from('<3f', current, 120)
        for hand in range(2):
            self.set(hand, active=False)

    def set(self, hand, point=(0,0), *, pressed=False, active=True, dashboard=False):
        offset = 136 + hand*120
        px, py = point
        # Aim straight ahead from the selected point on the .8 m wide prompt.
        hx, hy, hz = self.head
        meters, center_y = (2.5, 0.) if dashboard else (.8, -.2)
        world = hx + (px-WIDTH/2)*meters/WIDTH, hy + center_y - (py-HEIGHT/2)*meters/WIDTH, hz - .2
        struct.pack_into('<7f', self.packet, offset, 0., 0., 0., 1., *world)
        struct.pack_into('<f', self.packet, offset+72, float(pressed))  # trigger_value
        self.packet[offset+105] = active
        self.packet[offset+112] = pressed  # trigger_click
        self.socket.sendall(self.packet)


def accent_mask():
    """The agreement link, checkbox and button borders use this blue-green color."""
    bgra = framebuffer().astype(np.int16)
    b, g, r = np.moveaxis(bgra, -1, 0)
    return (b > 100) & (g > 100) & (b-r > 35) & (g-r > 35)


def counts_by_eye(mask):
    return [int(part.sum()) for part in np.hsplit(mask, 2)]


def colored_pixels():
    return counts_by_eye(accent_mask())


class LanguageProbe:
    """Compare the colored hyperlink in two locales at identical compositor coordinates."""
    def english_reference(self, panel):
        image = np.empty((HEIGHT, WIDTH, 4), dtype=np.uint8)
        panel.texture(render_settings(image, 'agreement', locale=steam_locale('english')))
        def visible():
            mask = accent_mask()
            return mask if min(counts_by_eye(mask)) > 100 else None
        self.english = wait_for(visible, 'English reference page in both eyes')

    def observe_japanese(self):
        mask = accent_mask()
        self.added = mask & ~self.english
        self.removed = self.english & ~mask
        # Other accent-colored controls are identical. Require both the
        # appearance of new strokes and the removal of old strokes per eye.
        return min(*counts_by_eye(self.added), *counts_by_eye(self.removed)) >= 25

    def match_sdk(self):
        mask = accent_mask()
        fractions = []
        for expected, actual in ((self.added, mask), (self.removed, ~mask)):
            fractions.extend(matches / total for matches, total in
                             zip(counts_by_eye(expected & actual), counts_by_eye(expected)))
        # Check both directions independently. An empty panel or unrelated
        # full-color surface must not pass by matching only the background.
        return fractions if min(fractions) > .94 else None


class ObservedPage:
    def __init__(self, panel, locale):
        self.panel = panel
        self.checked_frames = []
        self.events_seen = []
        size = (HEIGHT, WIDTH, 4)
        self.reference = [render_settings(np.empty(size, dtype=np.uint8), 'agreement', checked=checked, locale=locale)
                          for checked in (False, True)]

    def texture(self, image):
        self.panel.texture(image)
        states = [i for i, candidate in enumerate(self.reference) if np.array_equal(image, candidate)]
        if len(states) != 1:
            raise AssertionError('Unexpected agreement page rendered')
        self.checked_frames.append(bool(states[0]))

    def events(self):
        for event in self.panel.events():
            self.events_seen.append(event)
            yield event

    def show_dashboard(self):
        raise AssertionError('Later must not open a second dashboard')

    def quit(self):
        self.panel.quit()


def verify_page(remote, language, locale):
    primary = wait_for(lambda: primary_state('Remote HMD'), 'focused HelloXR primary')
    baseline = colored_pixels()
    settings = EyeSettings('/tmp/first-use/UserSettings.ini')
    checkbox, later = center(CONSENT), center(LATER)
    with contextlib.ExitStack() as cleanup:
        panel = OpenXRDashboardOverlay(cleanup, agreement=True)
        language.english_reference(panel)
        page = ObservedPage(panel, locale)
        phases = []
        phase = 0
        entered = time.monotonic()
        start = entered
        edge_at = 0
        colored = checked_colors = None

        def check_primary():
            result = client_states('Remote HMD')
            active = result.get('SRanipal Linux calibration overlay',{})
            if result.get('HelloXR') != primary or not all(active.get(k) for k in ('foc','disp','ovly')):
                raise AssertionError(f'Primary or overlay lost focus: {result}')

        def move(name):
            nonlocal phase, entered, edge_at
            check_primary()
            phases.append(name)
            phase += 1
            entered = time.monotonic()
            edge_at = len(page.events_seen)

        def edge(kind, hand):
            return any(len(ev) == 3 and ev[0] == kind and ev[2] == hand
                       for ev in page.events_seen[edge_at:])

        def tick(_):
            nonlocal colored, checked_colors
            now = time.monotonic()
            if now - entered > 6 or now - start > 42:
                raise AssertionError(f'Controller replay stalled at phase {phase}: '
                                     f'{page.events_seen[-8:]}, cursors={panel._cursor_points}, '
                                     f'frames={page.checked_frames}, colors={colored}/{baseline}')
            if settings.path.exists():
                raise AssertionError('Agreement state was written before a confirmed choice')
            if phase == 0 and now - entered > .2:
                colored = colored_pixels()
                if (min(np.subtract(colored, baseline)) > 20 and page.checked_frames == [False]
                        and language.observe_japanese()):
                    if any(point is not None for point in panel._cursor_points):
                        raise AssertionError('Inactive controllers have a cursor')
                    remote.set(0,checkbox,pressed=True)
                    move('rendered stereo prompt with both controllers inactive')
            elif phase == 1 and panel._cursor_points[0] is not None and now-entered > .15:
                remote.set(0,checkbox)
                move('activated left controller with trigger held')
            elif phase == 2 and now-entered > .2:
                if page.checked_frames != [False] or any(ev[0] in ('down','up') for ev in page.events_seen):
                    raise AssertionError('Activating with a held trigger generated a click')
                remote.set(0,checkbox,pressed=True)
                move('released initial trigger without selecting')
            elif phase == 3 and edge('down',0):
                remote.set(0,(-500.,400.))
                move('pressed over checkbox and released off panel')
            elif phase == 4 and edge('cancel',0):
                remote.set(0,checkbox,pressed=True)
                move('off-panel release canceled selection')
            elif phase == 5 and edge('down',0):
                remote.set(0,checkbox)
                move('pressed and released checkbox with left controller')
            elif phase == 6 and page.checked_frames == [False,True]:
                checked_colors = colored_pixels()
                # Enabling the Calibrate button changes its gray border to cyan.
                if min(np.subtract(checked_colors, colored)) > 15:
                    remote.set(1,later)
                    move('checked state displayed in both eyes')
            elif phase == 7 and panel._cursor_points[1] is not None:
                remote.set(1,later,pressed=True)
                move('right controller aimed at Later')
            elif phase == 8 and edge('down',1):
                remote.set(1,later)
                move('released Later')
            time.sleep(.01)

        status = run_agreement(page,settings,sleep=tick)
        state = settings.read()
        if status != 0 or (state.read_eula,state.accepted,state.enabled) != (1,1,1):
            raise AssertionError(f'Wrong final agreement state: {status}, {state}')
        if phases[-1:] != ['released Later'] or page.checked_frames != [False,True]:
            raise AssertionError(f'Unexpected agreement exit: {phases}, {page.checked_frames}')
        check_primary()
    wait_for(lambda:'SRanipal Linux calibration overlay' not in client_states('Remote HMD'), 'overlay teardown')
    if primary_state('Remote HMD') != primary:
        raise AssertionError('HelloXR lost its primary session at teardown')
    return {'device':'Monado Remote HMD','controller_profile':'Valve Index','hardware_tested':False,
            'overlay_and_primary_focused':True,'teardown_preserved_primary':True,
            'viewport_px_per_eye':[320,360], 'unchecked_ui_pixels':colored,'checked_ui_pixels':checked_colors,
            'baseline_ui_pixels':baseline,'phases':phases,
            'checked_frames':page.checked_frames,'accepted':state.accepted,'exit_status':status}


def main():
    if os.environ.get('XDG_RUNTIME_DIR') != '/tmp/user' or not Path('/hello_xr').is_file():
        raise RuntimeError('Use tools/verify_monado_overlay.sh --dashboard')
    # Both standalone console entries and the SDK-spawned child read this
    # private Steam profile using production language discovery.
    steam = Path.home() / '.steam/registry.vdf'
    steam.parent.mkdir(parents=True)
    steam.write_text('"Registry" { "HKCU" { "Software" { "Valve" { "Steam" { "Language" "japanese" } } } } }')
    locale = steam_locale('japanese')
    if dashboard_locale() != locale:
        raise AssertionError('The private Steam language was not selected')
    Path('/tmp/user').chmod(0o700)
    Path('/tmp/fb').mkdir()
    os.environ.update(P_OVERRIDE_ACTIVE_CONFIG='remote', SRANIPAL_LINUX_OPENXR_HELPER=str(HELPER))
    # The forced XCB target uses half the HMD dimensions. Fit both complete
    # 320 x 360 views onto the isolated 640 x 360 Xvfb framebuffer.
    config = Path.home()/'.config/monado/config_v0.json'
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({'remote':{'version':0,'port':4242,'view_count':2,
                                             'w_pixels':1280,'h_pixels':720,'w_meters':.13,'h_meters':.07}}))
    subprocess.run(['cmake','-S','/project','-B',BUILD],check=True,stdout=subprocess.DEVNULL)
    subprocess.run(['cmake','--build',BUILD,'--target',HELPER.name,'SRanipal'],check=True,stdout=subprocess.DEVNULL)
    with contextlib.ExitStack() as stack:
        stack.enter_context(service(['Xvfb',':89','-screen','0','640x360x24','-fbdir','/tmp/fb','-nocursor','-nolisten','tcp']))
        wait_for(lambda:Path('/tmp/.X11-unix/X89').is_socket(),'private X server')
        stack.enter_context(service(['monado-service']))
        wait_for(lambda:Path('/tmp/user/monado_comp_ipc').is_socket(),'private Monado socket')
        conn = stack.enter_context(socket.create_connection(('127.0.0.1',4242),timeout=3))
        remote = RemoteControllers(conn)
        stack.enter_context(service(['/hello_xr','-g','Vulkan2']))
        from monado_dashboard_sdk import verify_sdk_dashboard
        language = LanguageProbe()
        report = verify_page(remote, language, locale)
        report['localization'] = {'steam_token':'japanese', 'resource':locale.resource,
                                  'english_only_link_pixels_by_eye':counts_by_eye(language.removed),
                                  'japanese_only_link_pixels_by_eye':counts_by_eye(language.added)}
        report['legacy_sdk_dashboard'] = verify_sdk_dashboard(remote, report, colored_pixels, language.match_sdk)
        version = re.search(r"Monado\(XRT\).*? '([^']+)' starting up", Path('/tmp/monado-service.log').read_text())
        report.update(monado_version=version.group(1) if version else None,
                      vulkan_icd=Path(os.environ['VK_DRIVER_FILES']).name, focused_primary='HelloXR')
        inputs = ('native/openxr_overlay.c', 'native/sranipal_linux.c', 'native/user_config.c',
                  'src/sranipal_linux/calibration_dashboard.py', 'src/sranipal_linux/eye_agreement.py',
                  'src/sranipal_linux/dashboard_session.py', 'src/sranipal_linux/dashboard_settings.py',
                  'src/sranipal_linux/dashboard_locale.py', 'src/sranipal_linux/dashboard_settings_view.py',
                  'src/sranipal_linux/dashboard_text.py', 'src/sranipal_linux/assets/dashboard-labels.json',
                  'src/sranipal_linux/openxr_dashboard.py', 'tests/monado_dashboard_scene.py',
                  'tests/monado_dashboard_sdk.py', 'tools/verify_monado_overlay.sh')
        report['source_sha256'] = {name:hashlib.sha256((Path('/project')/name).read_bytes()).hexdigest()
                                   for name in inputs}
        print(json.dumps(report,indent=2))


if __name__ == '__main__':
    main()
