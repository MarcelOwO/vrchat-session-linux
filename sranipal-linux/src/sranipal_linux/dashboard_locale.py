"""Select the dashboard's Unity resource, culture and HTC link from Steam's client language."""
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import stat


# Steam token -> (Unity resource ID, HTC website region). The .NET culture
# matches the resource except for English, which explicitly selects en-US.
_ROUTES = {
    'czech': ('cs', 'cz'), 'danish': ('da', 'dk'), 'dutch': ('nl', 'nl'),
    'english': ('en', 'us'), 'finnish': ('fi', 'fi'), 'french': ('fr', 'fr'),
    'german': ('de', 'de'), 'italian': ('it', 'it'), 'japanese': ('ja', 'jp'),
    'koreana': ('ko', 'us'), 'latam': ('es-US', 'latam'), 'norwegian': ('nb', 'no'),
    'polish': ('pl', 'pl'), 'russian': ('ru', 'ru'), 'schinese': ('zh-CN', 'cn'),
    'spanish': ('es', 'es'), 'swedish': ('sv', 'se'), 'tchinese': ('zh-TW', 'tw'),
}


@dataclass(frozen=True)
class DashboardLocale:
    resource: str
    culture: str
    learn_more_url: str


def steam_locale(token):
    """The original compares raw Steam tokens case-sensitively, including whitespace."""
    resource, region = _ROUTES.get(token, _ROUTES['english'])
    return DashboardLocale(resource, 'en-US' if resource == 'en' else resource,
                           f'https://www.htc.com/{region}/terms/learn-more/')


_MAX_BYTES = 1024 * 1024
_STEAM_KEY = ['registry', 'hkcu', 'software', 'valve', 'steam']
_TOKEN = re.compile(r'\s+|//[^\r\n]*|[{}]|"(?:[^"\\\r\n]|\\[^\r\n])*"|[^\s{}"\\]+')
_ESCAPE = re.compile(r'\\(["\\nrt])')
_ESCAPED = {'n': '\n', 'r': '\r', 't': '\t', '"': '"', '\\': '\\'}


def _registry_language(document):
    """Read only Registry/HKCU/Software/Valve/Steam/language from text KeyValues."""
    parents = []
    pending = language = None
    offset = 0
    if '\0' in document:
        raise ValueError('Unexpected NUL in Steam registry')
    while offset < len(document):
        match = _TOKEN.match(document, offset)
        if match is None:
            raise ValueError('Invalid Steam registry token')
        token = match.group()
        offset = match.end()
        if token.isspace() or token.startswith('//'):
            continue
        if token == '{':
            if pending is None or len(parents) >= 64:
                raise ValueError('Invalid Steam registry nesting')
            parents.append(pending)
            pending = None
        elif token == '}':
            if not parents or pending is not None:
                raise ValueError('Unexpected closing brace in Steam registry')
            parents.pop()
        else:
            if token[0] == '"':
                token = _ESCAPE.sub(lambda m: _ESCAPED[m[1]], token[1:-1])
            if pending is None:
                pending = token.lower()
            else:
                if parents == _STEAM_KEY and pending == 'language' and language is None:
                    language = token
                pending = None
    if parents or pending is not None:
        raise ValueError('Incomplete Steam registry')
    return language


def _read_bounded(path):
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError('Expected a regular dashboard resource')
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
            raise ValueError('Invalid dashboard resource file')
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError('Dashboard resource exceeds one MiB')
    return data


def dashboard_locale(home=None):
    """Use the native Steam profile, or the Flatpak profile when the former is absent."""
    home = Path.home() if home is None else Path(home)
    for root in (home, home/'.var/app/com.valvesoftware.Steam'):
        try:
            raw = _read_bounded(root/'.steam/registry.vdf')
            token = _registry_language(raw.decode('utf-8-sig'))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            break
        return steam_locale(token)
    return steam_locale(None)


def _catalog_path():
    xdg = Path(os.environ.get('XDG_DATA_HOME', ''))
    if not xdg.is_absolute():
        xdg = Path.home()/'.local/share'
    return xdg/'sranipal-linux/dashboard-labels.json'


@lru_cache(maxsize=1)
def _native_labels():
    catalog = files('sranipal_linux').joinpath('assets').joinpath('dashboard-labels.json')
    with catalog.open(encoding='utf-8') as stream:
        return json.load(stream)


def _imported_labels(resource):
    try:
        catalog = json.loads(_read_bounded(_catalog_path()))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(catalog, dict) or catalog.get('version') != 1:
        return {}
    locales = catalog.get('labels')
    if not isinstance(locales, dict) or not isinstance(locales.get(resource), dict):
        return {}
    return {key: value for key, value in locales[resource].items()
            if key in IMPORTABLE_LABELS and isinstance(value, str) and 0 < len(value) <= 1024}


def load_dashboard_labels(locale=None):
    """Load native translations, then use any locally imported 1.3.1.1 control labels."""
    resource = (locale or dashboard_locale()).resource
    catalog = _native_labels()
    labels = dict(catalog.get(resource, catalog['en']))
    labels.update(_imported_labels(resource))
    return labels


DASHBOARD_FIELDS = {
    'calibrate': 'eye_dashboard_landing_calibrate_button_label',
    'toggle': 'eye_dashboard_landing_enable_toggle_label',
    'test': 'eye_dashboard_test_button_label',
    'close': 'eye_dashboard_test_close_button_label',
    'look_at_targets': 'eye_dashboard_test_direction',
    'last_calibration': 'eye_dashboard_landing_last_calibration',
}
AGREEMENT_FIELDS = {
    'title': 'eye_eula_title',
    'learn_more': 'eye_eula_learn_more_in_browser',
    'later': 'eye_eula_learn_later',
    'calibrate_now': 'eye_eula_learn_calibrate_now',
}
AGE_KEYS = ('minute', 'minutes', 'hour', 'hours', 'day', 'days')
IMPORTABLE_LABELS = frozenset(DASHBOARD_FIELDS) | frozenset(AGREEMENT_FIELDS) | {
    'age_' + unit for unit in AGE_KEYS
}


def localized_calibration_age(when, now, labels):
    seconds = max(0, int((now - when).total_seconds()))
    days = seconds // 86400
    if days > 7:
        return when.strftime(labels['date_format_am' if when.hour < 12 else 'date_format_pm'])
    if days:
        count, unit = days, 'day'
    elif seconds >= 3600:
        count, unit = seconds // 3600, 'hour'
    else:
        count, unit = max(1, seconds // 60), 'minute'
    key = 'age_' + (unit if count == 1 else unit + 's')
    return labels[key].replace('{count}', str(count))
