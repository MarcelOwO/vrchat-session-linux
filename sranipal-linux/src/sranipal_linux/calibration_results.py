"""Strict calibration response bodies and portable opaque-blob storage.

Response types come from service 1.16.36.0 VA410050. This module consumes
the body after transport header/prefix removal; it does not infer framing.
The disk format is ours, not a claimed vendor calibration-file format.
"""
from dataclasses import dataclass
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import tempfile

MAX_BLOB_BYTES = 1024 * 1024 - 35
_ACKS = frozenset((1010,1020,1030,1031,1060,1070,1080,1081,1110,1470))

@dataclass(frozen=True)
class CalibrationResult:
    status: int
    per_eye_result: int | None = None
    blob: bytes | None = None

    @property
    def platform_per_eye_result(self):
        """Return the Windows service's 1032/1071 output value, if available.

        This is a numeric compatibility mapping, not an interpretation of
        individual eyes or a calibration-quality indication. The original
        operations are available for protocol versions >= 0x10008; this
        property does not perform protocol negotiation or enforce that gate.
        """
        if self.per_eye_result is None:
            return None
        return self.per_eye_result if self.per_eye_result in (1, 2) else 3

def decode_calibration_result(reply,*,backend=None):
    """Decode successful bodies; preserve error status without guessing data.

    The 1032/1071 uint32 is retained unchanged. Its meaning is not yet
    recovered; do not treat it as a boolean calibration-quality score.
    """
    if type(reply.status) is not int or not 0<=reply.status<=0xffffffff:
        raise ValueError('Invalid status')
    if type(reply.opcode) is not int or reply.opcode not in _ACKS | {1032,1071,1100}:
        raise ValueError('Unsupported calibration response opcode')
    if not isinstance(reply.payload,bytes) or len(reply.payload)>MAX_BLOB_BYTES+9:
        raise ValueError('Invalid calibration response body')
    if reply.status:
        return CalibrationResult(reply.status)
    from .control_backend import control_backend
    if control_backend(backend)=='rust':
        from .rust_control import transform
        raw=transform(2,reply.opcode,reply.payload)
        if reply.opcode in _ACKS:return CalibrationResult(0)
        if reply.opcode in (1032,1071):return CalibrationResult(0,per_eye_result=struct.unpack('<I',raw)[0])
        return CalibrationResult(0,blob=raw)
    body=reply.payload
    if reply.opcode in _ACKS:
        if body:raise ValueError('Acknowledgment has unexpected data')
        return CalibrationResult(0)
    if reply.opcode in (1032,1071):
        if len(body)!=9 or body[:5]!=b'\x02\0\0\0\x04':
            raise ValueError('Expected uint32 calibration result (wire tag 2)')
        return CalibrationResult(0,per_eye_result=struct.unpack('>I',body[5:])[0])
    if len(body)<9 or body[0]!=0x15:
        raise ValueError('Expected calibration blob')
    enclosing,size=struct.unpack_from('>II',body,1)
    if enclosing!=size+4 or size!=len(body)-9 or size>MAX_BLOB_BYTES:
        raise ValueError('Inconsistent calibration blob lengths')
    return CalibrationResult(0,blob=body[9:])

@dataclass(frozen=True)
class CalibrationArchive:
    device_identity: str
    blob: bytes
    profile_id: int | None = None

    def __post_init__(self):
        if self.profile_id is not None and (type(self.profile_id) is not int or not 0 <= self.profile_id <= 0xffffffff):
            raise ValueError('Profile ID must be uint32')
        if not isinstance(self.device_identity,str) or not 1<=len(self.device_identity)<=512:
            raise ValueError('A stable device identity is required')
        if not isinstance(self.blob,bytes) or not 1<=len(self.blob)<=MAX_BLOB_BYTES:
            raise ValueError('Expected nonempty bounded calibration data')

    def restore_plan(self, session):
        from .calibration_restore import CalibrationRestorePlan
        if self.profile_id is None:
            raise ValueError('Calibration archive lacks an observed profile ID')
        return CalibrationRestorePlan.from_session(session, self.profile_id, self)

    def _checksum(self):
        digest = hashlib.sha256()
        if self.profile_id is not None:
            identity = self.device_identity.encode('utf-8')
            digest.update(struct.pack('<II', self.profile_id, len(identity)))
            digest.update(identity)
        digest.update(self.blob)
        return digest.hexdigest()

    def save(self,path,*,replace=False,calibration=None):
        owner = getattr(calibration, '_native', None)
        if owner is not None:
            from .rust_calibration_profile import save_archive
            return save_archive(self, path, replace=replace, owner=owner)
        data={'format':'sranipal-linux-calibration-v1','device_identity':self.device_identity,
              'sha256':self._checksum(),
              'blob_base64':base64.b64encode(self.blob).decode('ascii')}
        if self.profile_id is not None:
            data.update(format='sranipal-linux-calibration-v2', profile_id=self.profile_id)
        # Publish only a finished snapshot. A hard link creates the requested
        # name atomically and fails if another retrieval already published it.
        path=Path(path)
        with tempfile.NamedTemporaryFile(delete=False, mode='w',encoding='utf-8',dir=path.parent,
                                         prefix='.calibration-',suffix='.tmp') as stream:
            try:
                json.dump(data,stream,sort_keys=True)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
                if replace:
                    os.replace(stream.name,path)
                else:
                    os.link(stream.name,path)
            finally:
                Path(stream.name).unlink(missing_ok=True)

    @classmethod
    def load(cls,path,*,device_identity,calibration=None):
        if not isinstance(device_identity, str):
            raise ValueError('Archive format or device identity mismatch')
        owner = getattr(calibration, '_native', None)
        if owner is not None:
            from .rust_calibration_profile import load_archive
            return load_archive(path, device_identity=device_identity, owner=owner)
        archive = cls._read(path)
        if archive.device_identity != device_identity:
            raise ValueError('Archive format or device identity mismatch')
        return archive

    @classmethod
    def load_bound(cls, path):
        """Read a v2 archive whose checksum covers the serial and profile ID."""
        archive = cls._read(path)
        if archive.profile_id is None:
            raise ValueError('Conditional restore requires an archive with an observed profile ID')
        return archive

    @classmethod
    def _read(cls, path):
        # A profile read may run on the eye service thread during stop.
        # Opening a FIFO without NONBLOCK would stall tracking indefinitely.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError('Calibration archive must be a regular file')
            raw=stream.read(2*MAX_BLOB_BYTES+4097)
        if len(raw)>2*MAX_BLOB_BYTES+4096:raise ValueError('Archive exceeds storage budget')
        try:
            data=json.loads(raw)
            fields = {'format','device_identity','sha256','blob_base64'}
            version = data['format']
            if version == 'sranipal-linux-calibration-v2':
                fields.add('profile_id')
                if data['profile_id'] is None:
                    raise ValueError('Missing profile ID')
            elif version != 'sranipal-linux-calibration-v1':
                raise ValueError('Unknown calibration archive format')
            if set(data)!=fields:
                raise ValueError('Unexpected archive fields')
            blob=base64.b64decode(data['blob_base64'],validate=True)
            archive=cls(data['device_identity'],blob,data.get('profile_id'))
            if archive._checksum()!=data['sha256']:
                raise ValueError('Calibration checksum mismatch')
            return archive
        except (TypeError,KeyError,UnicodeError) as error:
            raise ValueError('Malformed calibration archive') from error
