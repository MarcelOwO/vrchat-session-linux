"""Inspect application collections and feature-report lengths in HID descriptors."""
from .eye_hid import REPORT_LENGTH


class HidDescriptorError(ValueError):
    """A descriptor is malformed or uses an unsupported usage delimiter."""


def _parse(descriptor, feature_id=None):
    """Collect application usages and fields belonging to the selected feature ID."""
    if not isinstance(descriptor, bytes):
        raise TypeError('descriptor must be bytes')
    page = None
    report_id = 0
    report_size = report_count = None
    application = None
    feature_fields = []
    stack = []
    usages = []
    ambiguous_usage = False
    depth = 0
    result = []
    pos = 0
    while pos < len(descriptor):
        prefix = descriptor[pos]
        pos += 1
        if prefix == 0xfe:
            if pos + 2 > len(descriptor):
                raise HidDescriptorError('truncated long item header')
            size = descriptor[pos]
            pos += 2
            if pos + size > len(descriptor):
                raise HidDescriptorError('truncated long item')
            if feature_id is not None:
                raise HidDescriptorError('unsupported long item in feature descriptor')
            pos += size
            continue
        size = (0, 1, 2, 4)[prefix & 3]
        if pos + size > len(descriptor):
            raise HidDescriptorError('truncated item')
        value = int.from_bytes(descriptor[pos:pos + size], 'little')
        pos += size
        kind, tag = (prefix >> 2) & 3, prefix >> 4
        if kind == 1:
            if tag == 0:
                page = value
            elif tag == 7:
                report_size = value
            elif tag == 8:
                if feature_id is not None and not 1 <= value <= 255:
                    raise HidDescriptorError('invalid report ID')
                report_id = value
            elif tag == 9:
                report_count = value
            elif tag == 10:
                stack.append((page, report_size, report_id, report_count))
            elif tag == 11:
                if not stack:
                    raise HidDescriptorError('global stack underflow')
                page, report_size, report_id, report_count = stack.pop()
        elif kind == 2:
            if tag == 0:
                usages.append((value >> 16, value & 0xffff) if size == 4 else (page, value))
            elif tag in (1, 2, 10):
                ambiguous_usage = True
        elif kind == 0:
            if tag == 10:
                if depth == 0 and value == 1:
                    if ambiguous_usage or not usages or usages[0][0] is None:
                        raise HidDescriptorError('application collection lacks usage')
                    application = len(result)
                    result.append(usages[0])
                depth += 1
            elif tag == 12:
                if not depth:
                    raise HidDescriptorError('collection underflow')
                depth -= 1
                if not depth:
                    application = None
            elif tag == 11 and report_id == feature_id:
                if not report_size or not report_count:
                    raise HidDescriptorError('feature report has no size or count')
                feature_fields.append((application, report_size * report_count, bool(value & 1)))
            usages.clear()
            ambiguous_usage = False
    if depth or stack:
        raise HidDescriptorError('unclosed collection or global stack')
    return tuple(result), feature_fields


def top_level_usages(descriptor: bytes,*,backend=None) -> tuple[tuple[int, int], ...]:
    """Return the usage page and usage of each top-level application collection."""
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_hid import usages
        return usages(descriptor)
    usages, _ = _parse(descriptor)
    return usages


def has_tracking_status_report(descriptor: bytes,*,backend=None) -> bool:
    """Check the size and application ownership of HTC feature report 4.

    HID concatenates all Feature fields for the same ID on the interface,
    including fields in other collections. Input and Output have their own
    offset spaces. The ID byte itself is outside the descriptor's bit count.
    """
    from .wire_backend import wire_backend
    if wire_backend(backend)=='rust':
        from .rust_hid import transform
        return bool(transform(7,descriptor)[0])
    usages, fields = _parse(descriptor, feature_id=4)
    if not fields:
        return False
    application = fields[0][0]
    if application is None or usages[application] != (0xff00, 1):
        return False
    if any(owner != application for owner, _, _ in fields):
        return False
    if sum(bits for _, bits, _ in fields) != (REPORT_LENGTH - 1) * 8:
        return False
    # Constant padding can occur in a report. The command and status bytes
    # written by both valid SetEyeStatus packets must fall on data bits.
    from .eye_hid import build_tracking_status
    command = int.from_bytes(build_tracking_status(1,backend='python')[1:], 'little')
    offset = 0
    for _, bits, constant in fields:
        if constant and (command >> offset) & ((1 << bits) - 1):
            return False
        offset += bits
    return True
