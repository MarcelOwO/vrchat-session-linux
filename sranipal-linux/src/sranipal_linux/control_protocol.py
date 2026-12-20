"""Protocol requirements at Tobii USB control entry points, before submission."""


class UnsupportedControlProtocol(ValueError):
    """The platform service returns status 2 without a USB transaction."""


TRACKER_PROPERTIES_MIN_VERSION = 0x10004

_MINIMUM_VERSION = {
    1330: TRACKER_PROPERTIES_MIN_VERSION, 1031: 0x10004, 1081: 0x10004, 1470: 0x10004, 1490: 0x10004,
    3160: 0x10007, 3170: 0x10007, 1032: 0x10008, 1071: 0x10008,
}


def require_control_protocol(version, opcode, *, eyes=3):
    minimum = _MINIMUM_VERSION.get(opcode)
    if opcode == 1080 and eyes != 3:
        minimum = 0x10008
    if version is not None and minimum is not None and version < minimum:
        raise UnsupportedControlProtocol(
            f'Opcode {opcode} requires protocol {minimum:#x}, tracker negotiated {version:#x}')


def validate_calibration_command(version, command):
    # The two discard methods use the same 1080 builder. Only the newer
    # monocular entry point passes 1 or 2 in the final typed uint32.
    eyes = int.from_bytes(command.payload[-4:], 'big') if command.opcode == 1080 else 3
    require_control_protocol(version, command.opcode, eyes=eyes)
