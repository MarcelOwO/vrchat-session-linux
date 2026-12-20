"""Read a bounded Windows Tobii `calibration.setpm` profile.

The outer file contains little-endian lengths for metadata and payload; the
payload starts with the calibration ID followed by opaque device bytes. The
file does not identify its device: the caller must supply the source serial.
"""
from dataclasses import dataclass
import os
import stat
import struct
from .calibration_results import CalibrationArchive,MAX_BLOB_BYTES

MAX_METADATA=1024*1024
MAX_PAYLOAD=16*1024*1024

@dataclass(frozen=True)
class WindowsCalibrationProfile:
    profile_id: int
    metadata: bytes
    archive: CalibrationArchive

    @classmethod
    def decode(cls,data,*,device_identity):
        if not isinstance(data,bytes) or len(data)<12:raise ValueError('Truncated calibration profile')
        metadata_size=struct.unpack_from('<I',data)[0]
        if not 1<=metadata_size<=MAX_METADATA:raise ValueError('Invalid calibration profile metadata length')
        offset=4+metadata_size
        if offset+4>len(data):raise ValueError('Truncated calibration profile metadata')
        metadata=data[4:offset]
        if metadata[0]!=1:raise ValueError('Unsupported calibration profile version')
        size=struct.unpack_from('<I',data,offset)[0];offset+=4
        if not 5<=size<=MAX_PAYLOAD or size-4>MAX_BLOB_BYTES or len(data)!=offset+size:
            raise ValueError('Invalid calibration profile payload length')
        profile_id=struct.unpack_from('<I',data,offset)[0]
        return cls(profile_id,metadata,CalibrationArchive(device_identity,data[offset+4:]))

    @classmethod
    def load(cls,path,*,device_identity):
        flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError('Windows calibration profile must be a regular file')
            data=stream.read(MAX_METADATA+MAX_PAYLOAD+9)
        if len(data)>MAX_METADATA+MAX_PAYLOAD+8:raise ValueError('Calibration profile exceeds file budget')
        return cls.decode(data,device_identity=device_identity)

    @property
    def device_identity(self):return self.archive.device_identity

    def restore_plan(self,session):
        from .calibration_restore import CalibrationRestorePlan
        return CalibrationRestorePlan.from_session(session,self.profile_id,self.archive)
