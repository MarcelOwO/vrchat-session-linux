"""Read-only discovery of facial-camera candidates through Linux sysfs.

The Windows module prefers USB 0bb4:0321 or name HTC Multimedia Camera,
then falls back to name USB Camera-OV580. USB parent matching does not prove
that a video node exposes a usable capture stream; the caller must negotiate
and validate its format before use.
"""
from dataclasses import dataclass, field
from pathlib import Path
import errno
import hashlib
import json
import os
import re
import stat

@dataclass(frozen=True)
class FacialCameraCandidate:
    node: str
    usb_id: str | None
    name: str
    priority: int
    sysfs_device: str
    video_index: int | None = None
    usb_serial: bytes | None = field(default=None, repr=False)

    @property
    def camera_id(self):
        """Identify this discovery snapshot across processes and video-node renumbering."""
        from .facial_discovery_backend import facial_discovery_backend
        if facial_discovery_backend()=='rust':
            from .rust_facial_discovery import metadata
            return metadata(self)
        serial = self.usb_serial.hex() if self.usb_serial is not None else None
        fields = [self.sysfs_device, self.usb_id, self.name, self.video_index, serial]
        return hashlib.sha256(json.dumps(fields, separators=(',', ':')).encode('ascii')).hexdigest()


class FacialDiscoveryError(RuntimeError):pass

class FacialCameraNotFound(FacialDiscoveryError):
    """No eligible facial capture node is currently visible."""

class FacialCameraChanged(ValueError):
    """The opened character device differs from the selected sysfs snapshot."""


def _optional_camera_attribute(path):
    try:
        with path.open('rb') as attribute:
            data = attribute.read(4097)
    except FileNotFoundError:
        return None
    if len(data) > 4096:
        raise OSError(errno.EOVERFLOW, 'Facial camera attribute exceeds 4096 bytes', str(path))
    return data


def discover_facial_cameras(sysfs=Path('/sys')):
    from .facial_discovery_backend import facial_discovery_backend
    if facial_discovery_backend()=='rust':
        from .rust_facial_discovery import discover
        return discover(sysfs)
    root=Path(sysfs);found=[]
    try:
        entries = sorted((root / 'class/video4linux').iterdir())
    except FileNotFoundError:
        return ()
    for entry in entries:
        if not re.fullmatch(r'video[0-9]+',entry.name):continue
        try:
            name=(entry/'name').read_text().strip()
            device=(entry/'device').resolve(strict=True)
            identity=None
            usb_parent=None
            for parent in (device,*device.parents):
                if (parent/'idVendor').is_file() and (parent/'idProduct').is_file():
                    vid=(parent/'idVendor').read_text().strip().lower()
                    pid=(parent/'idProduct').read_text().strip().lower()
                    if re.fullmatch('[0-9a-f]{4}',vid) and re.fullmatch('[0-9a-f]{4}',pid):identity=vid+':'+pid
                    usb_parent=parent
                    break
            if identity=='0bb4:0321' or name=='HTC Multimedia Camera':priority=0
            elif name=='USB Camera-OV580':priority=1
            else:continue
            serial = _optional_camera_attribute(usb_parent/'serial') if usb_parent is not None else None
            if serial is not None:
                serial = serial.rstrip(b'\n') or None
            index_data = _optional_camera_attribute(entry/'index')
            try:
                index = int(index_data) if index_data is not None else None
            except ValueError:
                index = None
            if index is not None and not 0 <= index <= 0xffffffff:
                raise ValueError(f'Invalid facial video index for {entry.name}')
            found.append(FacialCameraCandidate('/dev/'+entry.name,identity,name,priority,str(device),index,serial))
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN):
                raise
    return tuple(sorted(found,key=lambda x:(x.priority,x.node)))

def verify_open_camera(candidate, fd, *, sysfs=Path('/sys')):
    """Bind a capture fd to the discovery snapshot and return its USB ancestor."""
    if not isinstance(candidate, FacialCameraCandidate):
        raise TypeError('Expected discovered camera')
    info = os.fstat(fd)
    if not stat.S_ISCHR(info.st_mode):
        raise ValueError('Expected a video character device')
    entry = Path(sysfs)/'dev/char'/f'{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}'
    interface = (entry/'device').resolve(strict=True)
    if interface != Path(candidate.sysfs_device):
        raise FacialCameraChanged('Opened video interface changed since discovery')
    if candidate.video_index is not None and int((entry/'index').read_text()) != candidate.video_index:
        raise FacialCameraChanged('Opened video index changed since discovery')
    if candidate.usb_id is None and (entry/'name').read_text().strip() != candidate.name:
        raise FacialCameraChanged('Opened camera name changed since discovery')
    for parent in (interface, *interface.parents):
        if (parent/'idVendor').is_file() and (parent/'idProduct').is_file():
            identity = ':'.join((parent/key).read_text().strip().lower() for key in ('idVendor','idProduct'))
            if identity != candidate.usb_id:
                raise FacialCameraChanged('Opened camera USB identity changed since discovery')
            if candidate.usb_serial is not None and (parent/'serial').read_bytes().rstrip(b'\n') != candidate.usb_serial:
                raise FacialCameraChanged('Opened camera serial changed since discovery')
            return parent
    if candidate.usb_id is not None:
        raise FacialCameraChanged('Opened video interface has no USB device ancestor')
    return None


def select_facial_camera(candidates,*,node=None,require_confirmed_format=False):
    from .facial_discovery_backend import facial_discovery_backend
    if facial_discovery_backend()=='rust':
        from .rust_facial_discovery import select
        return select(candidates,node=node,require_confirmed_format=require_confirmed_format)
    candidates=tuple(candidates)
    if node=='auto':
        from .lip_v4l2 import probe_capture_node
        unavailable_probe = False
        for rank in sorted({camera.priority for camera in candidates}):
            confirmed, untested = [], []
            for camera in candidates:
                if camera.priority != rank:
                    continue
                try:
                    supported = probe_capture_node(camera)
                except FacialCameraChanged:
                    continue
                except OSError as error:
                    if error.errno in (errno.ENOENT, errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN):
                        continue
                    raise
                if supported:
                    confirmed.append(camera)
                elif supported is None:
                    unavailable_probe = True
                    if not require_confirmed_format:
                        untested.append(camera)
            if confirmed or untested:
                return select_facial_camera(confirmed or untested)
        if require_confirmed_format and unavailable_probe:
            raise FacialCameraNotFound('Camera driver could not confirm the requested capture format with TRY_FMT')
        raise FacialCameraNotFound('No matching single-plane streaming camera')
    if node is not None:candidates=tuple(c for c in candidates if c.node==node)
    elif candidates:
        best=min(c.priority for c in candidates)
        candidates=tuple(c for c in candidates if c.priority==best)
    if not candidates:raise FacialCameraNotFound('No matching facial-camera candidate')
    if len(candidates)!=1:raise FacialDiscoveryError(f'Expected one facial-camera candidate; found {len(candidates)}')
    return candidates[0]

def select_reconnected_camera(candidates,original):
    """Select only one node matching the original USB interface location.

    Preserve the original serial and video index when sysfs supplied them.
    """
    from .facial_discovery_backend import facial_discovery_backend
    if facial_discovery_backend()=='rust':
        from .rust_facial_discovery import select
        return select(candidates,original=original)
    matches=tuple(candidate for candidate in candidates
                  if candidate.sysfs_device==original.sysfs_device
                  and candidate.usb_id==original.usb_id and candidate.name==original.name
                  and (original.video_index is None or candidate.video_index==original.video_index)
                  and (original.usb_serial is None or candidate.usb_serial==original.usb_serial))
    if not matches:
        raise FacialDiscoveryError('No camera at the original interface')
    if len(matches)>1:
        # Some drivers omit the video index and expose a metadata sibling.
        # Only the original identity matches are eligible for format probing.
        return select_facial_camera(matches,node='auto')
    return matches[0]
