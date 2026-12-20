"""Explicit Linux UVC transport for the recovered facial-camera property.

Construction does not issue ioctls or open devices. The caller owns the file
descriptor and must bind it to the same camera whose descriptors were parsed.
Physical compatibility is unverified.
"""
import ctypes as C
from dataclasses import dataclass
import fcntl
import time
from pathlib import Path
from .lip_property_call import PROPERTY_SET_GUID_BYTES,property_header

@dataclass(frozen=True)
class ExtensionUnit:
    configuration: int
    interface: int
    alternate: int
    unit: int
    guid: bytes
    controls: bytes

    def supports(self,selector):
        return (type(selector) is int and selector>0 and selector<=len(self.controls)*8
                and bool(self.controls[(selector-1)//8]&(1<<((selector-1)%8))))

def extension_units(descriptors):
    """Parse USB descriptor bytes; only VideoControl extension units qualify."""
    if not isinstance(descriptors,bytes) or len(descriptors)>1024*1024:raise ValueError('Expected bounded USB descriptors')
    position=0;configuration=None;interface=None;units=[];configuration_end=None
    while position<len(descriptors):
        if configuration_end is not None and position==configuration_end:
            configuration=None;interface=None;configuration_end=None
        if len(descriptors)-position<2:raise ValueError('Truncated USB descriptor')
        length,kind=descriptors[position:position+2]
        if length<2 or position+length>len(descriptors):raise ValueError('Invalid USB descriptor length')
        if configuration_end is not None and position+length>configuration_end:raise ValueError('Descriptor exceeds configuration')
        start=position
        data=descriptors[position:position+length];position+=length
        if kind==2:
            if length<9:raise ValueError('Truncated configuration descriptor')
            if configuration_end is not None:raise ValueError('Nested USB configuration')
            total=int.from_bytes(data[2:4],'little')
            if total<length or start+total>len(descriptors):raise ValueError('Invalid configuration total length')
            configuration_end=start+total
            configuration=data[5];interface=None
        elif kind==4:
            if length<9:raise ValueError('Truncated interface descriptor')
            interface=(data[2],data[3],data[5],data[6])
        elif kind==0x24 and interface is not None and interface[2:]==(14,1) and length>=3 and data[2]==6:
            if configuration is None or length<24:raise ValueError('Incomplete extension-unit descriptor')
            pins=data[21];size_position=22+pins
            if size_position>=length:raise ValueError('Truncated extension-unit sources')
            size=data[size_position]
            if length!=24+pins+size or not data[3] or not size:raise ValueError('Invalid extension-unit controls')
            units.append(ExtensionUnit(configuration,interface[0],interface[1],data[3],data[4:20],data[size_position+1:size_position+1+size]))
    return tuple(units)

def select_camera_extension(units,*,configuration,interface=None):
    matches=[u for u in units if u.configuration==configuration and u.alternate==0
             and (interface is None or u.interface==interface)
             and u.guid==PROPERTY_SET_GUID_BYTES and u.supports(2)]
    if len(matches)!=1:raise ValueError(f'Expected one facial-camera extension unit; found {len(matches)}')
    return matches[0]

class XuQuery(C.Structure):
    _fields_=[('unit',C.c_uint8),('selector',C.c_uint8),('query',C.c_uint8),
              ('size',C.c_uint16),('data',C.POINTER(C.c_uint8))]

UVCIOC_CTRL_QUERY=(3<<30)|(C.sizeof(XuQuery)<<16)|(ord('u')<<8)|0x21

class UvcPropertyOperation:
    """Borrow a selected video FD for explicit GET/SET operations.

    Windows topology node IDs and USB unit IDs are separate namespaces. The
    supplied reference_node is only checked against the modeled Windows header.
    Errors propagate without automatic retries or HRESULT translation.
    """
    def __init__(self,fd,unit,*,reference_node=0):
        if type(fd) is not int or fd<0:raise ValueError('Expected an open video file descriptor')
        if not isinstance(unit,ExtensionUnit) or unit.guid!=PROPERTY_SET_GUID_BYTES or not unit.supports(2) or not 1<=unit.unit<=255:
            raise ValueError('Expected the selected facial-camera extension unit')
        property_header('get',reference_node)
        self.fd=fd;self.unit=unit;self.reference_node=reference_node;self.report_length=None

    def _query(self,query,data):
        buffer=(C.c_uint8*len(data)).from_buffer_copy(data)
        request=XuQuery(self.unit.unit,2,query,len(data),buffer)
        fcntl.ioctl(self.fd,UVCIOC_CTRL_QUERY,request)
        return bytes(buffer)

    def negotiate(self):
        """Explicitly read GET_LEN and GET_INFO; does not send SET_CUR."""
        self.report_length=None
        length=int.from_bytes(self._query(0x85,bytes(2)),'little')
        info=self._query(0x86,bytes(1))[0]
        if not 18<=length<=65535 or info&3!=3:raise ValueError('UVC control lacks required size or GET/SET support')
        self.report_length=length
        return length

    def __call__(self,header,buffer):
        if self.report_length is None:raise RuntimeError('Negotiate the UVC control first')
        direction=('get' if header==property_header('get',self.reference_node) else
                   'set' if header==property_header('set',self.reference_node) else None)
        if direction is None:raise ValueError('Unsupported camera property descriptor')
        if not isinstance(buffer,bytes) or len(buffer)!=self.report_length:raise ValueError('Wrong UVC report length')
        return 0,self._query(0x81 if direction=='get' else 0x01,buffer)

def _candidate_operation(candidate, fd, sysfs):
    from .lip_discovery import verify_open_camera
    parent=verify_open_camera(candidate,fd,sysfs=sysfs)
    if parent is None:raise ValueError('Opened video interface has no USB device ancestor')
    configuration=int((parent/'bConfigurationValue').read_text().strip())
    unit=select_camera_extension(extension_units((parent/'descriptors').read_bytes()),configuration=configuration)
    return UvcPropertyOperation(fd,unit)


# LCameraModule.dll RVA 0x5470 constructs these address/value pairs in order.
_SENSOR_SETTINGS = ((0x00,0x40), (0x08,0x01), (0x70,0x00),
                    (0x02,0xff), (0x03,0xff), (0x04,0xff), (0x0e,0xff),
                    (0x05,0xb2), (0x06,0xb2), (0x07,0xb2), (0x0f,0x03))


class FacialSensorControlError(RuntimeError):
    """A sensor operation failed after setup could have reached the device."""


def _control_exchange(operation, report, description):
    from .lip_camera_exchange import camera_property_exchange

    def write(buffer):
        return operation(property_header('set', 0), buffer)

    def read(buffer):
        return operation(property_header('get', 0), buffer)

    try:
        reply = camera_property_exchange(bytes(report), write, read, time.sleep)
    except OSError as error:
        raise FacialSensorControlError(f'{description} transfer failed: {error}') from error
    if reply.write_status or reply.status:
        raise FacialSensorControlError(f'{description} transfer failed (write {reply.write_status}, read {reply.status})')
    return reply


def _write_sensor_register(operation, length, address, value):
    # RVA 0x4df0 wraps a one-byte write, with the value at report offset 16.
    report = bytearray(length)
    report[:5] = bytes.fromhex('50 ab 60 01 01')
    report[8:13] = bytes((address, 0x90, 1, 0, 1))
    report[16] = value
    description = f'Facial sensor register 0x{address:02x}'
    reply = _control_exchange(operation, report, description)
    if reply.last_marker != 0x56:
        raise FacialSensorControlError(f'{description} did not receive a completion marker')


def _configure_facial_sensor(operation, length):
    for address, value in _SENSOR_SETTINGS:
        _write_sensor_register(operation, length, address, value)


class FacialStreamControl:
    """Configure the verified facial accessory using its negotiated UVC report size."""
    def __init__(self, candidate, fd, *, sysfs=Path('/sys')):
        if candidate.usb_id != '0bb4:0321':
            raise ValueError('Stream activation requires a VIVE Facial Tracker (0bb4:0321)')
        self.operation = _candidate_operation(candidate, fd, sysfs)
        self.length = self.operation.negotiate()
        if self.length not in (64, 384):
            raise ValueError(f'Unsupported facial tracker control length {self.length}')

    def configure_sensor(self):
        _configure_facial_sensor(self.operation, self.length)

    def release_sensor(self):
        # LCameraModule.dll Release calls RVA 0x53b0, writing zero to register 0.
        _write_sensor_register(self.operation, self.length, 0, 0)

    def set_enabled(self, enabled, *, wait_for_reply=False):
        report = bytes((0x50, 0x14, 0, int(enabled))).ljust(self.length, bytes(1))
        if not wait_for_reply:
            self.operation(property_header('set', 0), report)
            return
        # Start, Stop and Release all call the 0x4b80 exchange. Consume
        # each reply before issuing the following sensor command.
        # Start, Stop and Release discard the exchange result. Some working
        # accessories return a successful GET without a 0x56 marker here.
        # The first complete video buffer establishes whether capture started.
        action = 'enable' if enabled else 'disable'
        reply = _control_exchange(self.operation, report, f'Facial stream {action}')
        return {'completion_marker_seen': reply.last_marker == 0x56, 'last_marker': reply.last_marker,
                'write_calls': reply.write_calls, 'read_calls': reply.read_calls}


def facial_stream_control(candidate, fd, *, sysfs=Path('/sys'), configure_sensor=False):
    """Return the original callable interface, with optional setup on enable."""
    control = FacialStreamControl(candidate, fd, sysfs=sysfs)
    if not configure_sensor:
        return control.set_enabled
    def set_enabled(enabled):
        if enabled:
            control.configure_sensor()
            control.set_enabled(True, wait_for_reply=True)
        else:
            try:
                control.release_sensor()
            finally:
                control.set_enabled(False, wait_for_reply=True)
    return set_enabled


def query_candidate_packing(candidate,fd,*,sysfs=Path('/sys'),wait=time.sleep):
    """Explicit mode query bound to the opened video node's sysfs interface."""
    from .lip_camera_exchange import query_camera_packing_with_property_operation
    operation = _candidate_operation(candidate, fd, sysfs)
    result=query_camera_packing_with_property_operation(operation.negotiate(),0,operation,wait)
    if result.validated_mode is None:raise RuntimeError('Camera mode query did not complete successfully')
    return result.validated_mode
