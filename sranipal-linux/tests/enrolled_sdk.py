"""Select the enrolled SDK profile for offline integration tests."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch


ENROLLED_CONFIG_HOME = Path(__file__).resolve().parent / 'fixtures' / 'enrolled'
ENROLLED_CONFIG = ENROLLED_CONFIG_HOME / 'sranipal-linux' / 'SRanipalConfig.ini'


def use_enrolled_sdk_profile():
    """A unittest module fixture for clients that load the default XDG settings."""
    environment = patch.dict(os.environ, XDG_CONFIG_HOME=str(ENROLLED_CONFIG_HOME))
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    os.environ.pop('SRANIPAL_LINUX_USER_CONFIG', None)


def enrolled_eye_sdk(function):
    """Use a read-only fixture, including in subprocesses that clear SRanipal overrides."""
    return patch.dict(os.environ, XDG_CONFIG_HOME=str(ENROLLED_CONFIG_HOME),
                      SRANIPAL_LINUX_USER_CONFIG=str(ENROLLED_CONFIG))(function)
