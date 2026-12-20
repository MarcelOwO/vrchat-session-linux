"""Select a calibration presenter without opening a runtime or a headset."""
import json
import os
from pathlib import Path
import platform
import sys


def _active_runtime_manifest():
    override = os.environ.get('XR_RUNTIME_JSON')
    if override:
        return Path(override)

    # OpenXR loader "Linux Active Runtime Location": both names in the user
    # directory take precedence over architecture-specific system defaults.
    config_home = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    if not config_home.is_absolute():
        config_home = Path.home() / '.config'
    config_dirs = (os.environ.get('XDG_CONFIG_DIRS') or '/etc/xdg').split(os.pathsep)
    names = (f'active_runtime.{platform.machine()}.json', 'active_runtime.json')
    for directory in (config_home, *map(Path, config_dirs), Path('/etc')):
        if directory.is_absolute():
            for name in names:
                candidate = directory / 'openxr/1' / name
                if candidate.is_file():
                    return candidate
    return None


def default_openvr_library():
    return os.environ.get('SRANIPAL_LINUX_OPENVR_LIBRARY',
                          'openvr_api.dll' if os.name == 'nt' else 'libopenvr_api.so')


def presentation_backend(requested=None, *, library=None, helper=None):
    if requested is None:
        requested = os.environ.get('SRANIPAL_LINUX_CALIBRATION_BACKEND', 'auto')
    if requested in ('openvr', 'openxr'):
        return requested
    if requested != 'auto':
        raise ValueError('Select the auto, openvr or openxr presentation backend')
    if helper is not None:
        return 'openxr'
    if library is not None or sys.platform != 'linux':
        return 'openvr'
    path = _active_runtime_manifest()
    if path is not None and path.is_file():
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return 'openvr'
        runtime = data.get('runtime') if isinstance(data, dict) else None
        if isinstance(runtime, dict):
            name = runtime.get('name')
            library_path = runtime.get('library_path')
            if isinstance(library_path, str) and library_path and (
                    (isinstance(name, str) and name.casefold() == 'monado')
                    or Path(library_path).name == 'libopenxr_monado.so'):
                return 'openxr'
    return 'openvr'
