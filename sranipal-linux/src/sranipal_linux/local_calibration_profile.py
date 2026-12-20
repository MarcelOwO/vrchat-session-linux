"""The Linux service's per-user, per-tracker calibration profile."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path

from .calibration_results import CalibrationArchive


def tracker_state_path(serial, directory, suffix):
    if not isinstance(serial, str) or not serial:
        raise ValueError('Tracker settings require a device serial')
    state_home = Path(os.environ.get('XDG_STATE_HOME', ''))
    if not state_home.is_absolute():
        state_home = Path.home()/'.local/state'
    filename = hashlib.sha256(serial.encode('utf-8')).hexdigest() + suffix
    return state_home/'sranipal-linux'/directory/filename


@dataclass(frozen=True)
class LocalCalibrationProfile:
    device_identity: str
    path: Path

    @classmethod
    def for_device(cls, serial):
        return cls(serial, tracker_state_path(serial, 'calibration', '.json'))

    def load(self, *, calibration=None):
        try:
            archive = CalibrationArchive.load(self.path, device_identity=self.device_identity, calibration=calibration)
        except FileNotFoundError:
            return None
        if archive.profile_id is None:
            raise ValueError('Local calibration archive lacks an observed profile ID')
        return archive

    def restore_plan(self, session):
        archive = self.load(calibration=getattr(session, 'calibration', None))
        return archive.restore_plan(session) if archive is not None else None
