"""Interactive first-use eye tracking choice shared by the dashboard and legacy SDK."""
from contextlib import ExitStack
import time
import webbrowser

from .dashboard_locale import dashboard_locale
from .dashboard_session import claim_agreement, wait_for_panel
from .dashboard_settings_view import panel_labels, render_settings, settings_action


def run_agreement(overlay, settings, *, open_url=webbrowser.open, sleep=time.sleep, info_url=None, locale=None):
    import numpy as np
    from .calibration_dashboard import HEIGHT, WIDTH

    locale = locale or dashboard_locale()
    if info_url is None:
        info_url = locale.learn_more_url
    locale, labels = panel_labels(locale)
    checked = False
    pressed = {}
    browser_requests = 0
    detail = ''
    shown = None
    while True:
        if (checked, detail) != shown:
            image = np.empty((HEIGHT, WIDTH, 4), dtype=np.uint8)
            render_settings(image, 'agreement', checked=checked, detail=detail, locale=locale, labels=labels)
            overlay.texture(image)
            shown = checked, detail
        for event, point, *pointer in overlay.events():
            hand = pointer[0] if pointer else 0
            if event == 'quit':
                overlay.quit()
                return 1034
            if event == 'hidden':
                pressed.clear()
                continue
            if event == 'cancel':
                pressed.pop(hand, None)
                continue
            action = settings_action('agreement', point, checked)
            if event == 'down':
                pressed[hand] = action
                continue
            if event != 'up':
                continue
            clicked = pressed.pop(hand, None) == action and action is not None
            if not clicked:
                continue
            detail = ''
            if action == 'consent':
                checked = not checked
            elif action == 'open-link':
                if browser_requests < 2:
                    browser_requests += 1
                    try:
                        if not open_url(info_url):
                            detail = labels['browser_error']
                    except (OSError, webbrowser.Error):
                        detail = labels['browser_error']
            elif action in ('later', 'calibrate'):
                try:
                    if checked:
                        settings.update(read_eula=True, accepted=True, enabled=True)
                    else:
                        settings.update(read_eula=True)
                except (OSError, ValueError) as error:
                    detail = labels['save_error'].format(error=error)
                    continue
                if checked and action == 'calibrate':
                    overlay.show_dashboard()
                return 0 if checked else 1034
        sleep(1 / 60)


def launch_agreement(settings, library, *, backend='openvr', show_dashboard=None):
    if settings.read().accepted == 1:
        return 0
    open_dashboard = False
    def select_dashboard():
        nonlocal open_dashboard
        open_dashboard = True

    with ExitStack() as cleanup:
        if not claim_agreement(cleanup):
            return 2005
        if settings.read().accepted == 1:
            return 0
        if backend == 'openxr':
            from .openxr_dashboard import OpenXRDashboardOverlay
            wait_for_panel(cleanup)
            overlay = OpenXRDashboardOverlay(cleanup, agreement=True, show_dashboard=select_dashboard)
        else:
            from .calibration_dashboard import OpenVR
            from .dashboard_agreement_overlay import AgreementOverlay
            vr = cleanup.enter_context(OpenVR(library, 2))
            overlay = AgreementOverlay(vr, cleanup)
        status = run_agreement(overlay, settings)
    if open_dashboard and show_dashboard is not None:
        # Release the foreground and destroy the prompt session before creating
        # another interactive OpenXR session or returning focus to its owner.
        show_dashboard()
    return status
