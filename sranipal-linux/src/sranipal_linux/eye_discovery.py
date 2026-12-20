"""Read-only discovery of reference HTC control and Tobii USB candidates.

Topology is reported, not treated as proof that interfaces belong together.
Selecting a device never opens it; LinuxEyeUsb rechecks identity on open.
"""
from dataclasses import dataclass
from pathlib import Path
import errno
import re
from .eye_discovery_backend import eye_discovery_backend
from .hid_descriptor import HidDescriptorError, top_level_usages

@dataclass(frozen=True)
class EyeUsbCandidate:
    sysfs_name: str
    device_node: str
    topology: str

@dataclass(frozen=True)
class EyeHidCandidate:
    node: str
    usb_topology: str

@dataclass(frozen=True)
class TopologyRelationship:
    eye: EyeUsbCandidate
    hid: EyeHidCandidate
    shared_port_prefix: str | None
    port_distance: int | None

class DiscoveryError(RuntimeError):pass
class EyeDeviceNotFound(DiscoveryError):pass
class HidDeviceNotFound(DiscoveryError):pass

_HOTPLUG_ERRORS = {errno.ENOENT, errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN}

def _inventory_entries(directory):
    try:
        return sorted(directory.iterdir())
    except OSError as error:
        if error.errno in _HOTPLUG_ERRORS:
            return []
        raise

def _is_eye_usb(entry):
    if (entry/'idVendor').read_bytes().strip().lower() != b'2104':
        return False
    path = entry/'idProduct'
    try:
        product = path.read_bytes().strip().lower()
    except FileNotFoundError:
        # Distinguish an unplugged row from a persistently unreadable identity.
        if (entry/'idVendor').read_bytes().strip().lower() != b'2104':
            raise
    else:
        if re.fullmatch(b'[0-9a-f]{4}', product):
            return product == b'020f'
    raise OSError(errno.EINVAL, 'Invalid or missing USB product for vendor 2104', str(path))

def _usb_number(entry, field):
    path = entry / field
    try:
        number = int(path.read_text().strip())
        if 1 <= number <= 999:
            return number
    except FileNotFoundError:
        # A missing address on a still-present 2104:020f cannot be opened.
        # If the row disappeared too, let the scan treat it as hot-unplug.
        if not _is_eye_usb(entry):
            raise
    except ValueError:
        pass
    raise OSError(errno.EINVAL, 'Invalid or missing eye tracker USB address', str(path))

def discover_eye_usb(sysfs=Path('/sys')):
    if eye_discovery_backend() == 'rust':
        from . import rust_eye_discovery
        return rust_eye_discovery.discover_eye_usb(sysfs)
    candidates=[]
    for entry in _inventory_entries(Path(sysfs)/'bus/usb/devices'):
        # USB interface and root-hub rows have no device address of their own.
        if not re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', entry.name):
            continue
        try:
            if not _is_eye_usb(entry):continue
            bus = _usb_number(entry, 'busnum')
            device = _usb_number(entry, 'devnum')
            candidates.append(EyeUsbCandidate(entry.name,f'/dev/bus/usb/{bus:03d}/{device:03d}',entry.name))
        except OSError as error:
            if error.errno not in _HOTPLUG_ERRORS:
                raise
    return tuple(candidates)

def usb_hub_port(value):
    """Validate the Linux bus-port path used as the shared parent selector."""
    if eye_discovery_backend() == 'rust':
        from . import rust_eye_discovery
        return rust_eye_discovery.usb_hub_port(value)
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]*-[1-9][0-9]*(?:\.[1-9][0-9]*)*', value):
        raise ValueError('Expected a USB hub port path such as 1-2.3')
    return value

def select_eye_usb(candidates,*,sysfs_name=None,hub=None):
    if eye_discovery_backend() == 'rust':
        from . import rust_eye_discovery
        return rust_eye_discovery.select_eye_usb(candidates, sysfs_name=sysfs_name, hub=hub)
    candidates=tuple(candidates)
    if hub is not None:
        prefix=usb_hub_port(hub)+"."
        candidates=tuple(candidate for candidate in candidates if candidate.topology.startswith(prefix))
    if sysfs_name is not None:
        candidates=tuple(candidate for candidate in candidates if candidate.sysfs_name==sysfs_name)
    if not candidates:raise EyeDeviceNotFound('No matching eye USB device')
    if len(candidates)!=1:
        raise DiscoveryError(f'Expected exactly one matching eye USB device; found {len(candidates)}')
    return candidates[0]

def _htc_usb_device(device):
    for parent in (device, *device.parents):
        if re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', parent.name):
            if ((parent/'idVendor').read_text().strip().lower() == '0bb4'
                    and (parent/'idProduct').read_text().strip().lower() == '0309'):
                return parent
            break
    return None

def htc_usb_port(device):
    """Find the nearest USB device ancestor of a resolved HID sysfs entry."""
    if eye_discovery_backend() == 'rust':
        from . import rust_eye_discovery
        return rust_eye_discovery.htc_usb_port(device)
    usb = _htc_usb_device(device)
    return usb.name if usb is not None else None

def vive_pro_usb_port(device):
    """Match the original eye control driver's case-sensitive USB product."""
    if eye_discovery_backend() == 'rust':
        from . import rust_eye_discovery
        return rust_eye_discovery.htc_usb_port(device, require_product=True)
    usb = _htc_usb_device(device)
    if usb is None or (usb/'product').read_bytes() not in (b'VIVE Pro', b'VIVE Pro\n'):
        return None
    return usb.name

def _htc_hid_identity(device):
    fields = dict(line.split('=', 1) for line in (device/'uevent').read_text().splitlines() if '=' in line)
    try:
        return tuple(int(part, 16) for part in fields.get('HID_ID', '').split(':')) == (3, 0x0bb4, 0x0309)
    except ValueError:
        return False

def discover_eye_hid(sysfs=Path('/sys')):
    """Find verified HTC control HID nodes and their USB ancestor, read-only."""
    if eye_discovery_backend() == 'rust':
        from . import rust_eye_discovery
        return rust_eye_discovery.discover_eye_hid(sysfs)
    candidates=[]
    for entry in _inventory_entries(Path(sysfs)/'class/hidraw'):
        if not re.fullmatch(r'hidraw[0-9]+',entry.name):continue
        try:
            device=(entry/'device').resolve(strict=True)
            port = htc_usb_port(device)
            if port is not None and _htc_hid_identity(device):
                candidates.append(EyeHidCandidate('/dev/'+entry.name, port))
        except OSError as error:
            if error.errno not in _HOTPLUG_ERRORS:
                raise
    return tuple(candidates)

def select_eye_hid(candidates,*,usb_topology=None,hub=None):
    """Select exactly one HTC HID, optionally by its USB ancestor port."""
    if eye_discovery_backend() == 'rust':
        from . import rust_eye_discovery
        return rust_eye_discovery.select_eye_hid(candidates, usb_topology=usb_topology, hub=hub)
    candidates=tuple(candidates)
    if hub is not None:
        prefix=usb_hub_port(hub)+"."
        candidates=tuple(candidate for candidate in candidates if candidate.usb_topology.startswith(prefix))
    if usb_topology is not None:
        candidates=tuple(candidate for candidate in candidates if candidate.usb_topology==usb_topology)
    if not candidates:raise HidDeviceNotFound('No matching HTC control HID')
    if len(candidates)!=1:
        raise DiscoveryError(f'Expected exactly one matching HTC control HID; found {len(candidates)}')
    return candidates[0]

def discover_eye_status_hid(sysfs=Path('/sys')):
    """Return identity-matching hidraw candidates with the status HID usage.

    Read-only and deliberately strict. Descriptor absence, malformed data, or
    unsupported syntax exclude a candidate. The USB parent must report
    the headset's exact product name.
    """
    if eye_discovery_backend() == 'rust':
        from . import rust_eye_discovery
        return rust_eye_discovery.discover_eye_status_hid(sysfs)
    root = Path(sysfs)
    matches = []
    for candidate in discover_eye_hid(root):
        name = Path(candidate.node).name
        try:
            device = (root/'class/hidraw'/name/'device').resolve(strict=True)
            if vive_pro_usb_port(device) != candidate.usb_topology:
                continue
            descriptor = (device/'report_descriptor').read_bytes()
            if (0xff00, 1) in top_level_usages(descriptor):
                matches.append(candidate)
        except HidDescriptorError:
            continue
        except OSError as error:
            if error.errno not in _HOTPLUG_ERRORS:
                raise
    return tuple(matches)

def select_status_hid(*, usb_topology=None, hub=None, allow_fd_fallback=False):
    """Choose one control interface. The caller verifies its port and usage after open."""
    try:
        return select_eye_hid(discover_eye_status_hid(), usb_topology=usb_topology, hub=hub)
    except HidDeviceNotFound:
        if not allow_fd_fallback:
            raise
    # Some kernels expose the report descriptor only on the opened hidraw fd.
    return select_eye_hid(discover_eye_hid(), usb_topology=usb_topology, hub=hub)

def topology_relationship(eye,hid):
    """Describe common physical USB port ancestry; it is not device identity."""
    if eye_discovery_backend() == 'rust':
        from . import rust_eye_discovery
        return rust_eye_discovery.topology_relationship(eye, hid)
    if not isinstance(eye,EyeUsbCandidate) or not isinstance(hid,EyeHidCandidate):
        raise TypeError('Expected eye USB and HTC HID candidates')
    def parts(value):
        if not re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*',value):raise ValueError('Invalid USB topology')
        bus,ports=value.split('-',1)
        return int(bus),tuple(int(port) for port in ports.split('.'))
    bus_a,ports_a=parts(eye.topology);bus_b,ports_b=parts(hid.usb_topology)
    common=[]
    if bus_a==bus_b:
        for a,b in zip(ports_a,ports_b):
            if a!=b:break
            common.append(a)
    if not common:return TopologyRelationship(eye,hid,None,None)
    prefix=f"{bus_a}-"+'.'.join(map(str,common))
    return TopologyRelationship(eye,hid,prefix,len(ports_a)+len(ports_b)-2*len(common))
