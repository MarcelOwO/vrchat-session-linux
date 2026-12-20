"""ViveSR context request handlers for a Linux runtime backend."""
import struct
from .runtime_protocol import (EYE_SNAPSHOT_PROBE, FACIAL_SNAPSHOT_ACK, FACIAL_SNAPSHOT_OFFER, FULL_SNAPSHOT_ACK, SNAPSHOT_COMMAND,
                               SNAPSHOT_OFFER,
                               ModuleCommand, RuntimeRequestHeader)


class ContextRequests:
    """Serve one received context request using the runtime's context operations."""

    def __init__(self, backend, *, on_create=None, on_destroy=None, output_codec=None, control_codec=None):
        self.backend = backend
        self.snapshot_pid = None
        self.snapshot_families = ()
        self.eye_snapshots_enabled = False
        self.output_codec = output_codec
        self.control_codec = control_codec
        self.on_create = on_create
        self.on_destroy = on_destroy

    def handle(self, packet):
        if not isinstance(packet, bytes) or len(packet) < 14:
            raise ValueError("Incomplete ViveSR request")
        command = int.from_bytes(packet[6:8], 'little')
        if command == SNAPSHOT_COMMAND:
            header = RuntimeRequestHeader.decode(packet)
            if self.snapshot_pid != header.process_id:
                status, body = -2, b''
            elif header.field2 == EYE_SNAPSHOT_PROBE and not (header.field0 or header.field1):
                self.eye_snapshots_enabled = 2 in self.snapshot_families
                status, body = (0 if self.eye_snapshots_enabled else 1), b''
            elif header.field2 not in self.snapshot_families or (header.field2 == 2 and not self.eye_snapshots_enabled):
                status, body = 1, b''
            else:
                reader = self.backend.eye_snapshot if header.field2 == 2 else self.backend.facial_snapshot
                status, body = reader(header.process_id, header.field0, header.field1)
            return struct.pack('<Hi', header.sequence, status) + body

        if (command == 19 and self.eye_snapshots_enabled
                and packet[10:14] == struct.pack('<HH', 0x5352, 0)
                and self.snapshot_pid == int.from_bytes(packet[:4], 'little')):
            if len(packet) != 15:
                raise ValueError('Expected a bool parameter request')
            header = RuntimeRequestHeader.decode(packet[:14])
            status, value = self.backend.eye_image_capability(header.process_id, header.field0)
            return struct.pack('<Hi?', header.sequence, status, value)

        reply = self._dispatch(packet, command)
        if command in (1, 2):
            self.snapshot_pid = None
            self.snapshot_families = ()
            self.eye_snapshots_enabled = False
            if (command == 1 and packet[8:14] == struct.pack('<3H', 0, 0, FACIAL_SNAPSHOT_OFFER)
                    and packet[14:] == SNAPSHOT_OFFER and len(reply) == 6 and reply[2:] == bytes(4)):
                self.snapshot_families = tuple(kind for kind, name in ((2, 'eye_snapshot_supported'),
                        (3, 'facial_snapshot_supported')) if getattr(self.backend, name, False))
                if self.snapshot_families:
                    self.snapshot_pid = int.from_bytes(packet[:4], 'little')
                    # 0.1.7 uses the facial acknowledgement to keep its independent
                    # service activation. New clients can then opt in to hosted eyes.
                    self.eye_snapshots_enabled = self.snapshot_families == (2,)
                    return reply + (FULL_SNAPSHOT_ACK if self.eye_snapshots_enabled else FACIAL_SNAPSHOT_ACK)
        return reply

    def _dispatch(self, packet, command):
        if self.control_codec is not None:
            if command not in (17, 18):
                return self.control_codec.handle(packet, self.backend, on_create=self.on_create, on_destroy=self.on_destroy)
            if self.output_codec is not None:
                return self.output_codec.handle(packet, self.backend)
        header = RuntimeRequestHeader.decode(packet[:14])
        if 11 <= header.command <= 15:
            if len(packet) != 14:
                raise ValueError("Expected a header-only module lifecycle request")
            module_id, = struct.unpack_from("<h", packet, 8)
            if header.command in (12, 13):
                # Start/Stop's second API argument is the requesting process
                # ID, not a socket identity or a per-version reference count.
                status = self.backend.module_command(ModuleCommand(header.command), module_id,
                                                     process_id=header.process_id)
            else:
                status = self.backend.module_command(ModuleCommand(header.command), module_id)
            return struct.pack("<Hi", header.sequence, status)
        if header.command == 16:
            if len(packet) != 14:
                raise ValueError("Expected a header-only link request")
            source, destination, mode = struct.unpack_from("<hhh", packet, 8)
            status = self.backend.link_modules(source, destination, mode)
            return struct.pack("<Hi", header.sequence, status)
        if header.command == 10:
            if len(packet) != 14:
                raise ValueError("Expected a header-only module creation request")
            module_type, = struct.unpack_from("<h", packet, 8)
            status, module_id = self.backend.create_module(module_type)
            return struct.pack("<Hii", header.sequence, status, module_id)
        if header.command in (19, 20) and header.field2 == 3:
            if len(packet) != 22:
                raise ValueError("Expected a double module parameter")
            module_id, parameter = struct.unpack_from("<hh", packet, 8)
            if header.command == 20:
                value, = struct.unpack_from("<d", packet, 14)
                status, _ = self.backend.gaze_parameter(module_id, parameter, value)
                return struct.pack("<Hi", header.sequence, status)
            status, value = self.backend.gaze_parameter(module_id, parameter, None)
            return struct.pack("<Hid", header.sequence, status, value)
        if header.command == 20 and header.field2 == 0:
            if len(packet) != 15:
                raise ValueError("Expected a one-byte boolean property")
            module_id, parameter, _, value = struct.unpack_from("<hhhB", packet, 8)
            status = self.backend.set_bool(module_id, parameter, value)
            return struct.pack("<Hi", header.sequence, status)
        if header.command == 20 and header.field2 == 4:
            module_id, parameter = struct.unpack_from("<hh", packet, 8)
            expected = 30 if parameter in (7, 10) else 18
            if len(packet) != expected:
                raise ValueError("Invalid camera structure size")
            if not 5 <= parameter <= 12:
                return struct.pack("<Hi", header.sequence, 1)
            handle, = struct.unpack_from("<i", packet, 14)
            values = struct.unpack_from("<3f", packet, 18) if expected == 30 else ()
            status, _ = self.backend.calibration(module_id, parameter, handle, values)
            return struct.pack("<Hi", header.sequence, status)
        if header.command == 19 and header.field2 == 4:
            if len(packet) != 22:
                raise ValueError("Expected an eight-byte camera structure")
            module_id, parameter = struct.unpack_from("<hh", packet, 8)
            if parameter == 4:
                status, handle = self.backend.calibration(module_id, parameter, 0, ())
                return struct.pack("<HiiI", header.sequence, status, handle, 0)
            status, low, high = self.backend.get_clock_words(module_id, parameter)
            return struct.pack("<HiII", header.sequence, status, low, high)
        if header.command == 19:
            if len(packet) != 15 or header.field2 != 0:
                raise ValueError("Unsupported module property format")
            module_id, parameter = struct.unpack_from("<hh", packet, 8)
            status, value = self.backend.get_bool(module_id, parameter)
            return struct.pack("<Hi?", header.sequence, status, value)
        if header.command in (17, 18):
            if self.output_codec is not None:
                return self.output_codec.handle(packet, self.backend)
            count = header.field1
            if not 1 <= count <= 64 or len(packet) != 14 + 24*count:
                raise ValueError('Invalid multi-data descriptor array')
            fields = [struct.unpack_from('<H',packet,16+24*i)[0] for i in range(count)]
            if header.command == 18:
                status, sizes = self.backend.output_fields(header.field0, fields, sizes_only=True)
                payload = b''
            else:
                status, values = self.backend.output_fields(header.field0, fields, sequence=header.sequence)
                sizes = tuple(map(len, values))
                payload = b''.join(values)
            if status:
                # Both original multi-data handlers return only sequence and
                # status on failure; descriptors belong to successful replies.
                return struct.pack('<Hi', header.sequence, status)
            descriptors = bytearray(24*count)
            for i, field in enumerate(fields):
                struct.pack_into('<H', descriptors, 24*i+2, field)
                struct.pack_into('<Q', descriptors, 24*i+8, sizes[i])
            return struct.pack('<Hi',header.sequence,status) + descriptors + payload
        if header.command == 21:
            if len(packet) != 34:
                raise ValueError("Expected a 34-byte module-information request")
            module_id, = struct.unpack_from("<h", packet, 8)
            status, info = self.backend.get_module_info(module_id)
            return struct.pack("<Hi", header.sequence, status) + info.record
        if header.command == 1:
            # The runtime passes an empty name and option zero to the API.
            # The bytes following the header identify the client version.
            status = self.backend.create_context("", 0)
            notify = self.on_create
        elif header.command == 2:
            status = self.backend.destroy_context()
            notify = self.on_destroy
        else:
            raise ValueError("Unsupported ViveSR context command")
        reply = struct.pack("<Hi", header.sequence, status)
        if notify is not None:
            notify(status)
        return reply


def serve_context_connection(connection, requests):
    """Service one accepted TCP peer until orderly EOF or a protocol error.

    The owner supplies socket timeouts and closes the connection. Backend
    operations and listeners run on the caller's thread.
    """
    _serve_replies(connection, requests.handle, minimum_payload=14)


def serve_alive_connection(connection):
    """Answer probes on an accepted, dedicated runtime liveness connection."""
    # The original allocates a one-byte reply and the client discards its
    # contents. A fixed zero supplies the same length deterministically.
    _serve_replies(connection, lambda payload: bytes(1), minimum_payload=0)


def _serve_replies(connection, handle, *, minimum_payload):
    with connection.makefile("rb") as reader:
        if reader.read(8) != bytes.fromhex("0053500000300000"):
            raise ValueError("Expected a nanomsg REQ peer")
        connection.sendall(bytes.fromhex("0053500000310000"))
        while True:
            prefix = reader.read(8)
            if not prefix:
                return
            if len(prefix) != 8:
                raise ConnectionError("Truncated nanomsg frame length")
            length, = struct.unpack(">Q", prefix)
            if not 4 + minimum_payload <= length <= 27600000:
                raise ValueError("Invalid runtime request size")
            data = reader.read(length)
            if len(data) != length:
                raise ConnectionError("Truncated context request")
            identity = data[:4]
            if not identity[0] & 0x80:
                raise ValueError("Invalid nanomsg request ID")
            response = identity + handle(data[4:])
            connection.sendall(struct.pack(">Q", len(response)) + response)
