"""Last successful calibration shown by the SteamVR dashboard."""
import configparser
from datetime import datetime
import os
import secrets
import socket
from pathlib import Path
import tempfile


# A dashboard launch needs both the SDK error code and the independent Unity
# finish callback. Each bundled child inherits its own abstract socket name.
_DASHBOARD_FINISH = 'SRANIPAL_LINUX_DASHBOARD_FINISH'
_SOCKET_PREFIX = '\0sranipal-calibration-'


def dashboard_calibration(launch):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
        token = secrets.token_hex(16)
        receiver.bind(_SOCKET_PREFIX + token)
        previous = os.environ.get(_DASHBOARD_FINISH)
        os.environ[_DASHBOARD_FINISH] = token
        try:
            status = launch()
        finally:
            if previous is None:
                os.environ.pop(_DASHBOARD_FINISH, None)
            else:
                os.environ[_DASHBOARD_FINISH] = previous
        try:
            finish = receiver.recv(2, socket.MSG_DONTWAIT)
        except BlockingIOError:
            return status, None  # Older or custom presenter; only its exit status is available.
        return status, {b'1': True, b'0': False}.get(finish)


def report_dashboard_finish(success):
    token = os.environ.get(_DASHBOARD_FINISH, '')
    if len(token) != 32 or any(ch not in '0123456789abcdef' for ch in token):
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.sendto(b'1' if success else b'0', _SOCKET_PREFIX + token)
    except OSError:
        pass  # The dashboard can exit while calibration completes.


def _path():
    state = Path(os.environ.get('XDG_STATE_HOME', ''))
    if not state.is_absolute():
        state = Path.home()/'.local/state'
    return state/'sranipal-linux'/'calibration-history.ini'


def record_calibration_success(*, now=None, path=None):
    """Write the two CalibrationLog keys to the Linux user's dedicated history file."""
    when = datetime.now() if now is None else now
    path = _path() if path is None else Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='ascii', delete=False,
                                     dir=path.parent, prefix='.calibration-history-') as stream:
        temporary = Path(stream.name)
        try:
            stream.write(f'[CalibrationLog]\nEverCalibrated=1\nLastCalibrationDate={when:%Y%m%d%H%M%S}\n')
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def last_calibration(*, path=None):
    """Read local history, falling back to an explicitly configured Windows INI."""
    candidates = [Path(path)] if path is not None else [_path()]
    imported = os.environ.get('SRANIPAL_LINUX_USER_CONFIG')
    if path is None and imported:
        candidates.append(Path(imported))
    for candidate in candidates:
        try:
            with candidate.open('rb') as stream:
                data = stream.read(65537)
        except FileNotFoundError:
            continue
        if len(data) > 65536:
            raise ValueError('Calibration history exceeds 64 KiB')
        config = configparser.ConfigParser(interpolation=None)
        encoding = 'utf-16' if data.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
        config.read_string(data.decode(encoding))
        if not config.getint('CalibrationLog', 'EverCalibrated', fallback=0):
            return None
        return datetime.strptime(config.get('CalibrationLog','LastCalibrationDate'), '%Y%m%d%H%M%S')
    return None


def calibration_age(when, now):
    seconds = max(0, int((now - when).total_seconds()))
    days = seconds // 86400
    if days > 7:
        return when.strftime('%x %H:%M')
    if days:
        return f'{days} day{"s" if days != 1 else ""} ago'
    hours = seconds // 3600
    if hours:
        return f'{hours} hour{"s" if hours != 1 else ""} ago'
    minutes = max(1, seconds // 60)
    return f'{minutes} minute{"s" if minutes != 1 else ""} ago'
