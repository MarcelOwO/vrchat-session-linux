"""SteamVR dashboard controls for eye tracking and its first-use disclosure."""

from .dashboard_locale import dashboard_locale, load_dashboard_labels, steam_locale
from .dashboard_text import draw_text, has_text_shaping

HTC_EYE_TRACKING_URL = steam_locale('english').learn_more_url

# Pixel coordinates on the dashboard's 720 x 486 texture. The whole label
# next to a switch or checkbox is an interactive target.
TOGGLE = (60, 333, 380, 399)
CONSENT = (46, 219, 674, 286)
LEARN_MORE = (46, 156, 515, 208)
LATER = (46, 333, 281, 397)
CALIBRATE_NOW = (307, 333, 674, 397)
LANDING_CALIBRATE = (60, 232, 340, 305)
LANDING_TEST = (380, 232, 660, 305)

_BACKGROUND = (29, 37, 47, 255)
_INK = (225, 235, 243, 255)
_ACCENT = (91, 206, 207, 255)
_MUTED = (139, 151, 162, 255)


def settings_action(page, point, checked=False):
    if point is None:
        return None
    x, y = point
    if page == 'landing':
        choices = (('toggle', TOGGLE),)
    elif page == 'agreement':
        choices = (('consent', CONSENT), ('open-link', LEARN_MORE), ('later', LATER))
        if checked:
            choices += (('calibrate', CALIBRATE_NOW),)
    else:
        return None
    for action, (left, top, right, bottom) in choices:
        if left <= x < right and top <= y < bottom:
            return action
    return None


def draw_button(image, box, caption, locale, *, active=True, size=22):
    import cv2
    left, top, right, bottom = box
    color = _ACCENT if active else _MUTED
    cv2.rectangle(image, (left,top), (right-1,bottom-1), _BACKGROUND, -1)
    cv2.rectangle(image, (left,top), (right-1,bottom-1), color, 2)
    draw_text(image, caption, (left+7,top+3,right-7,bottom-3), locale=locale,
              size=size, center=True, color=_INK if active else _MUTED)


def panel_labels(locale=None, labels=None):
    locale = locale or dashboard_locale()
    if locale.resource != 'en' and not has_text_shaping():
        locale, labels = steam_locale('english'), None
    return locale, load_dashboard_labels(locale) if labels is None else labels


def render_settings(image, page, *, checked=False, detail='', locale=None, labels=None):
    """Paint a localized settings page into the caller's RGBA texture."""
    import cv2

    locale, labels = panel_labels(locale, labels)
    lang = locale.resource
    if page == 'landing':
        left, top, right, bottom = TOGGLE
        y = (top + bottom) // 2
        color = _ACCENT if checked else _MUTED
        cv2.rectangle(image, (left, y-13), (left+56,y+13), color, 2)
        x = left + (41 if checked else 15)
        cv2.circle(image, (x,y), 8, color, -1, cv2.LINE_AA)
        draw_text(image, labels['toggle'], (left+70,top,right,bottom), locale=lang)
        for box, key in ((LANDING_CALIBRATE, 'calibrate'), (LANDING_TEST, 'test')):
            draw_button(image, box, labels[key], lang, active=checked)
        return image

    if page != 'agreement':
        raise ValueError(f'Unknown settings page {page!r}')
    image[:] = _BACKGROUND
    draw_text(image, labels['title'], (46,12,674,68), locale=lang,size=32,bold=True)
    draw_text(image, labels['data_notice'], (46,69,674,110), locale=lang,size=21)
    draw_text(image, labels['image_notice'], (46,111,674,155), locale=lang,size=21)
    draw_text(image, labels['learn_more'], LEARN_MORE, locale=lang,size=20,color=_ACCENT)

    left, top, right, bottom = CONSENT
    y = (top+bottom)//2
    cv2.rectangle(image, (left,y-14), (left+28,y+14), _ACCENT, 2)
    if checked:
        cv2.line(image,(left+5,y),(left+12,y+7),_ACCENT,3,cv2.LINE_AA)
        cv2.line(image,(left+12,y+7),(left+24,y-8),_ACCENT,3,cv2.LINE_AA)
    draw_text(image, labels['consent'], (left+45,top,right,bottom), locale=lang,size=21)
    draw_button(image, LATER, labels['later'], lang)
    draw_button(image, CALIBRATE_NOW, labels['calibrate_now'], lang, active=checked)
    if detail:
        draw_text(image, detail.splitlines()[0][:1024], (46,402,674,478), locale=lang,
                  size=17,color=_MUTED,elide=True)
    return image
