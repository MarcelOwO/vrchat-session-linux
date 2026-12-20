"""Explicit local-profile decision for the source calibration-stop sequence."""
from dataclasses import dataclass
from .calibration_results import CalibrationArchive

@dataclass(frozen=True)
class CalibrationRestorePlan:
    """Device and local IDs come from a separately validated profile source.

    The device ID is optional only for an empty local profile. No device write
    is needed in that case, whatever ID the tracker might report.
    """
    device_profile_id: int | None
    local_profile_id: int
    archive: CalibrationArchive | None = None

    def __post_init__(self):
        ids = (self.local_profile_id,) if self.device_profile_id is None else (
            self.device_profile_id, self.local_profile_id)
        for value in ids:
            if type(value) is not int or not 0<=value<=0xffffffff:
                raise ValueError('Profile identifiers must be uint32')
        if self.device_profile_id is None and self.local_profile_id != 0:
            raise ValueError('No device calibration profile ID observed')
        if self.archive is not None and not isinstance(self.archive,CalibrationArchive):
            raise TypeError('Expected a calibration archive')
        if self.archive is not None and self.archive.profile_id not in (None, self.local_profile_id):
            raise ValueError('Calibration archive profile ID does not match local profile ID')
        if self.needs_restore and self.archive is None:
            raise ValueError('A changed nonzero local profile requires an archive')

    @property
    def needs_restore(self):
        return self.local_profile_id!=0 and self.local_profile_id!=self.device_profile_id

    def blob_for(self,identity,*,calibration=None):
        owner = getattr(calibration, '_native', None)
        if owner is not None:
            from .rust_calibration_profile import restore_blob
            return restore_blob(self.device_profile_id, self.local_profile_id, self.archive, identity, owner=owner)
        if not self.needs_restore:return None
        if not isinstance(identity,str) or identity!=self.archive.device_identity:
            raise ValueError('Calibration archive does not match device identity')
        return self.archive.blob

    @classmethod
    def from_session(cls,session,local_profile_id,archive=None):
        """Snapshot the observed device profile ID, preserving missing observations."""
        return cls(session.device_calibration_profile_id,local_profile_id,archive)


def startup_profile_action(device_id, local_id, *, calibration=None):
    """Decision at platform service VA 0x61baa3, after both IDs are known."""
    owner = getattr(calibration, '_native', None)
    if owner is not None:
        from . import rust_calibration_profile
        return rust_calibration_profile.startup_profile_action(device_id, local_id, owner=owner)
    for value in (device_id, local_id):
        if type(value) is not int or not 0 <= value <= 0xffffffff:
            raise ValueError('Startup calibration IDs must be observed uint32 values')
    if device_id == local_id:
        return 'unchanged'
    return 'apply' if local_id else 'start_stop'
