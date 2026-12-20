"""Explicit calibration archive transactions on an active eye session.

The archive format belongs to this project. Device identity comes from the
unit-information response; firmware binding and hardware behavior are unknown.
"""
from dataclasses import dataclass
from pathlib import Path
from .calibration import CalibrationError
from .calibration_results import CalibrationArchive
from .calibration_status import CALIBRATION_RESPONSE_OPCODES,htc_error_from_calibration_response

@dataclass(frozen=True)
class MaintenanceUpdate:
    operation: str
    accepted: bool
    device_status: int | None
    archive_path: Path | None
    storage_error: str | None = None
    htc_error: int | None = None
    read_error: str | None = None

class ChangedCalibrationProfile:
    """Persist a new device profile on the session owner thread."""

    def __init__(self, session, profile):
        self.session = session
        self.profile = profile
        self.maintenance = CalibrationMaintenance(session)
        self.generation = getattr(session, 'startup_profile_generation', None)
        self.error = None
        self.lookup_error = None

    def saved_current(self, maintenance, update):
        """An explicit save can recover the observed generation after a failed read."""
        if (update is not None and update.accepted and not update.storage_error
                and update.archive_path == self.profile.path
                and maintenance.saved_profile_generation == self.session.calibration_profile_generation):
            self.generation = maintenance.saved_profile_generation
            self.error = None
            self.lookup_error = None

    @property
    def has_new_profile(self):
        return bool(self.session.device_calibration_profile_id) and self.generation != self.session.calibration_profile_generation

    def advance(self, *, available):
        if self.maintenance.pending is not None:
            update = self.maintenance.advance()
            if update is not None:
                self.lookup_error = None
                self.error = update.read_error or update.storage_error
                if not update.accepted and not update.read_error:
                    self.error = f'Calibration retrieve returned {update.device_status}'
        session = self.session
        generation = session.calibration_profile_generation
        profile_id = session.device_calibration_profile_id
        if (self.maintenance.pending is not None or not available or not self.has_new_profile
                or getattr(session, 'device_property_pending', None) is not None
                or getattr(session, 'tracker_state_pending', None) is not None):
            return
        from .calibration import CalibrationState
        if session.calibration.state not in (CalibrationState.IDLE, CalibrationState.ACTIVE):
            return
        self.generation = generation
        try:
            archive = self.profile.load(calibration=session.calibration)
        except (OSError, RuntimeError, ValueError) as error:
            self.error = self.lookup_error = str(error)
            return
        self.lookup_error = None
        try:
            if archive is None or archive.profile_id != profile_id:
                self.maintenance.save_changed_profile(self.profile)
            self.error = None
        except (OSError, RuntimeError, ValueError) as error:
            self.error = str(error)


class CalibrationMaintenance:
    def __init__(self,session,*,access_guard=None):
        if access_guard is not None and not callable(access_guard):raise TypeError('Expected callable access guard')
        self.session=session;self.pending=None;self.last_update=None;self.uncertain=False
        self._access_guard=access_guard
        self.saved_profile_generation = None

    def _identity(self):
        info=self.session.unit_info
        serial=info.get('serial') if isinstance(info,dict) else None
        if not isinstance(serial,str) or not serial:raise RuntimeError('Device serial is unavailable')
        return serial

    def _send(self,operation,*args,archive_path=None):
        if self._access_guard is not None:self._access_guard()
        if self.uncertain:raise RuntimeError('Previous calibration outcome is uncertain')
        if self.pending is not None:raise RuntimeError('Calibration maintenance request is pending')
        command=self.session.calibrate(operation,*args)
        self.pending=(operation,command.message_id,command.opcode,archive_path)
        return command

    def save_changed_profile(self, profile):
        """A 3220 notification can arrive during an active calibration."""
        if profile.device_identity != self._identity():
            raise ValueError('Changed calibration profile belongs to another tracker')
        return self._retrieve(profile.path, local=True, operation='retrieve_changed_profile')

    def save_local(self):
        from .local_calibration_profile import LocalCalibrationProfile
        profile = LocalCalibrationProfile.for_device(self._identity())
        return self._retrieve(profile.path, local=True)

    def retrieve(self,path):
        return self._retrieve(Path(path), local=False)

    def _retrieve(self, path, *, local, operation='retrieve'):
        identity=self._identity()
        if not local and (path.exists() or path.is_symlink()):raise FileExistsError('Archive path already exists')
        profile_id=getattr(self.session, 'device_calibration_profile_id', None)
        generation=getattr(self.session, 'calibration_profile_generation', None)
        if local and profile_id is None:
            raise ValueError('No calibration profile ID observed')
        return self._send(operation,archive_path=(path,identity,profile_id,generation,local))

    def apply(self,path):
        identity=self._identity();path=Path(path)
        archive=CalibrationArchive.load(path,device_identity=identity,calibration=self.session.calibration)
        return self._send('apply',archive.blob,archive_path=(path,identity))

    def set_lens_configuration(self,first,second):
        """Set explicitly supplied source vectors; device units are unverified."""
        return self._send('set_lens_configuration',first,second)

    def set_ipd(self,value):
        """Use HTC's source IPD conversion; value is in meters."""
        from .tobii_commands import lens_vectors_from_ipd
        return self.set_lens_configuration(*lens_vectors_from_ipd(value))

    def set_openvr_ipd(self,value,*,system_available,property_error):
        """Apply an explicit OpenVR query outcome using HTC's fallback policy."""
        from .openvr_ipd import select_ipd_meters
        return self.set_ipd(select_ipd_meters(value,system_available=system_available,property_error=property_error))

    def advance(self):
        if self.pending is None:return None
        calibration=self.session.calibration
        operation,identity,opcode,archive_info=self.pending
        try:
            reply = calibration.reply_for(identity, opcode)
        except CalibrationError as error:
            self.pending = None
            if opcode == 1100:
                self.last_update = MaintenanceUpdate(operation, False, None, archive_info[0], read_error=str(error))
                return self.last_update
            self.uncertain = True
            return None
        if reply is None:return None
        self.pending=None
        path=archive_info[0] if archive_info else None
        storage_error=None
        if reply.status==0 and operation in ('retrieve','retrieve_changed_profile'):
            try:
                blob=calibration.last_result.blob
                _, serial, profile_id, generation, local = archive_info
                if generation != getattr(self.session, 'calibration_profile_generation', None):
                    profile_id = None
                if local:
                    if profile_id is None:
                        raise ValueError('Profile ID changed during retrieval')
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                CalibrationArchive(serial, blob, profile_id).save(path, replace=local, calibration=calibration)
                if local:
                    self.saved_profile_generation = generation
            except (OSError,ValueError) as error:storage_error=str(error)
        mapped=(htc_error_from_calibration_response(opcode,reply.status, calibration=calibration)
                if opcode in CALIBRATION_RESPONSE_OPCODES else None)
        update=MaintenanceUpdate(operation,reply.status==0,reply.status,path,storage_error,mapped)
        self.last_update=update
        return update
