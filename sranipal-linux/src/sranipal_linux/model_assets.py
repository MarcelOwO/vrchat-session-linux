"""Location of user-provisioned SRanipal prediction models."""
import os
from pathlib import Path


def asset_root(explicit=None):
    """Return a root containing model/, independent of the working directory."""
    if explicit is not None:
        return Path(explicit)
    configured = os.environ.get('SRANIPAL_LINUX_ASSETS')
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            raise ValueError('SRANIPAL_LINUX_ASSETS must be an absolute path')
        return path
    data = Path(os.environ.get('XDG_DATA_HOME', ''))
    if not data.is_absolute():
        data = Path.home() / '.local' / 'share'
    return data / 'sranipal-linux' / 'assets'
