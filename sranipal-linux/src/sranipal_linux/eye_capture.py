# SPDX-License-Identifier: GPL-3.0-only
"""Experimental offline Pro Eye USB packet decoding, NOT a live capture driver.

Adapted from ReVision (Blue-Doggo and contributors), GPL-3.0,
commit 05ce5f981a2311473d35f7920238426af80f09a7:
ReVision.EyeDevice/{EyeDevice.cs,Platform/BasePacket.cs,Platform/Server/*.cs}.
See docs/eye-usb-protocol.md and COPYING.ReVision.

No USB device is opened and no device command is transmitted by this module.
The builders reproduce the public reference's messages for offline inspection.
The reference requires Windows SRanipal initialization first; Linux cold-start,
HTC HID keepalive, and firmware-specific wire framing remain unverified.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import hmac
from pathlib import Path
import struct
from typing import Literal

VID_PID = (0x2104, 0x020F)
READ_ENDPOINT = 0x83
WRITE_ENDPOINT = 0x05
SUPPORTED_PROTOCOL = 65544
OFFERED_PROTOCOLS = range(0x10000, 0x10009)
MAX_PACKET_BYTES = 1024 * 1024
_HMAC_KEY = bytes.fromhex("70f05ecf0a28660cad5a6985aa9f8582")
_AUTH_TRAILER = bytes.fromhex("9930c7981993da873ade2b0a6219eb31")


def _float32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


class ProtocolError(ValueError):
    """A packet falls outside the explicitly supported reference profile."""


@dataclass(frozen=True)
class Packet:
    direction: int
    message_type: int
    message_id: int
    opcode: int
    payload: bytes
    payload_prefix: bytes


class PacketFramer:
    """Incrementally frame fragmented/coalesced USB data with bounded storage.

    ``total`` follows ReVision's receive-loop interpretation of the length field.
    ``excludes-prefix`` follows ReVision's outgoing serializer (field + 8).
    Select the mode explicitly from a known capture; no auto-detection occurs.
    A malformed packet resets buffered state and raises ProtocolError.
    """

    def __init__(self, *, length_mode: Literal["total", "excludes-prefix"],
                 max_packet_bytes: int = MAX_PACKET_BYTES):
        if length_mode not in ("total", "excludes-prefix"):
            raise ValueError("unknown length mode")
        if not 34 <= max_packet_bytes <= MAX_PACKET_BYTES:
            raise ValueError("max_packet_bytes must be 34..1048576")
        self.length_mode = length_mode
        self.max_packet_bytes = max_packet_bytes
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[Packet]:
        # Slice large capture chunks so concatenated packets do not require a
        # buffer larger than the one admitted packet.
        packets = []
        incoming = memoryview(data)
        while incoming:
            room = self.max_packet_bytes - len(self._buffer)
            if room == 0:
                self._buffer.clear()
                raise ProtocolError("packet exceeds storage budget")
            n = min(room, len(incoming))
            self._buffer.extend(incoming[:n])
            incoming = incoming[n:]
            try:
                while len(self._buffer) >= 8:
                    advertised = struct.unpack_from("<I", self._buffer, 4)[0]
                    total = advertised + (8 if self.length_mode == "excludes-prefix" else 0)
                    if not 32 <= total <= self.max_packet_bytes:
                        raise ProtocolError("invalid frame length")
                    if len(self._buffer) < total:
                        break
                    raw = bytes(self._buffer[:total])
                    del self._buffer[:total]
                    packets.append(decode_packet(raw))
            except ProtocolError:
                self._buffer.clear()
                raise
        return packets

    def finish(self) -> None:
        if self._buffer:
            raise ProtocolError(f"truncated final frame ({len(self._buffer)} buffered bytes)")


def decode_packet(raw: bytes) -> Packet:
    if not 32 <= len(raw) <= MAX_PACKET_BYTES:
        raise ProtocolError("invalid packet size")
    direction = struct.unpack_from("<I", raw)[0]
    typ, msg, reserved_a, opcode, reserved_b, payload_len = struct.unpack_from(">6I", raw, 8)
    if reserved_a or reserved_b:
        raise ProtocolError("unsupported nonzero reserved header fields")
    if payload_len != len(raw) - 32:
        raise ProtocolError("payload length differs from framed bytes")
    if payload_len == 0:
        return Packet(direction, typ, msg, opcode, b"", b"")
    if payload_len < 2:
        raise ProtocolError("missing two-byte payload prefix")
    return Packet(direction, typ, msg, opcode, raw[34:], raw[32:34])


class _Reader:
    def __init__(self, payload: bytes):
        self.data = memoryview(payload)
        self.pos = 0

    def take(self, n: int) -> bytes:
        if n < 0 or n > len(self.data) - self.pos:
            raise ProtocolError("truncated typed value")
        out = bytes(self.data[self.pos:self.pos+n])
        self.pos += n
        return out

    def value(self, typ: int, size: int) -> bytes:
        marker, length = struct.unpack(">BI", self.take(5))
        if marker != typ or length != size:
            raise ProtocolError(f"unexpected typed value: {marker:#x}/{length}")
        return self.take(size)

    def uint(self, typ: int = 2) -> int:
        return struct.unpack(">I", self.value(typ, 4))[0]

    def blob(self) -> bytes:
        marker, enclosing = struct.unpack(">BI", self.take(5))
        if marker != 0x15 or enclosing < 4:
            raise ProtocolError("invalid blob header")
        size = struct.unpack(">I", self.take(4))[0]
        if enclosing != size + 4:
            raise ProtocolError("inconsistent blob lengths")
        return self.take(size)

    def list_count(self) -> int:
        prologue = self.uint(5)
        if prologue & 0xFFFF != 0x100 or prologue >> 16 < 1:
            raise ProtocolError("unsupported list prologue")
        count = (prologue >> 16) - 1
        self.uint()  # Unknown count, retained only as an admitted typed uint.
        if count > 64:
            raise ProtocolError("list exceeds supported budget")
        return count

    def finish(self) -> None:
        if self.pos != len(self.data):
            raise ProtocolError("unconsumed payload bytes")


@dataclass(frozen=True)
class EyeImage:
    side: Literal["left", "right"]
    timestamp_us: int
    pixels: bytes
    width: int = 200
    height: int = 200

    def save_pgm(self, path: Path) -> None:
        """Save a newly named raw grayscale image, refusing to replace files."""
        with Path(path).open("xb") as f:
            f.write(f"P5\n{self.width} {self.height}\n255\n".encode("ascii"))
            f.write(self.pixels)


def decode_image(packet: Packet) -> EyeImage:
    """Decode the narrow 1291 image profile implemented by ReVision.

    Reject unknown columns, multiple image blobs/regions, absent timestamps,
    unsupported dimensions, and trailing bytes instead of guessing layouts.
    """
    if packet.opcode != 1291 or (packet.message_type != 0x53 and packet.message_id != 0):
        raise ProtocolError("not an unsolicited image collection")
    r = _Reader(packet.payload)
    prologue = r.uint(5)
    if prologue & 0xFFFF != 0xBB8:
        raise ProtocolError("unsupported image row prologue")
    columns = prologue >> 16
    if not 1 <= columns <= 64:
        raise ProtocolError("invalid image column count")
    timestamp = None
    side = None
    pixels = None
    seen = set()
    for _ in range(columns):
        if r.uint(5) != 0x20BB9:
            raise ProtocolError("invalid image column prologue")
        col = r.uint()
        if col == 0:
            break
        if col in seen:
            raise ProtocolError("duplicate image column")
        seen.add(col)
        if col == 1:
            timestamp = struct.unpack(">q", r.value(6, 8))[0]
        elif col in (2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13):
            r.uint()
        elif col == 8:
            if r.list_count() != 1 or r.uint(5) != 0x932C8:
                raise ProtocolError("exactly one supported region is required")
            region = r.uint()
            # ReVision ORs all fields, including fixed-point float bit patterns.
            # Preserve that behavior rather than infer a different region map.
            for _ in range(2):
                fixed = struct.unpack(">i", r.value(3, 4))[0]
                fp = _float32(_float32(fixed) * _float32(0.000015258789))
                region |= struct.unpack("<I", struct.pack("<f", fp))[0]
            for _ in range(6):
                region |= r.uint()
            side = "right" if region & 1 else "left"
        elif col == 14:
            for _ in range(r.list_count()):
                if r.uint(5) != 0x42EE0:
                    raise ProtocolError("unsupported LED configuration")
                for _ in range(3):
                    r.uint()
                r.value(3, 4)
        elif col == 15:
            pixels = r.blob()
        else:
            raise ProtocolError(f"unsupported image column {col}")
    r.finish()
    if side is None or timestamp is None or pixels is None:
        raise ProtocolError("image requires region, timestamp and pixels")
    if len(pixels) != 200 * 200:
        raise ProtocolError("only the reference's 200x200 grayscale image is supported")
    return EyeImage(side, timestamp, pixels)


def _uint(value: int) -> bytes:
    return struct.pack(">BII", 2, 4, value)


def _vector(values: list[int]) -> bytes:
    return struct.pack(">BII", 0x17, 4 + 4 * len(values), len(values)) + b"".join(
        struct.pack(">I", value) for value in values)


def _blob(data: bytes) -> bytes:
    return struct.pack(">BII", 0x15, len(data) + 4, len(data)) + data


def build_request(opcode: int, message_id: int, payload: bytes = b"") -> bytes:
    """Reproduce ReVision outgoing length semantics (field excludes first 8)."""
    if not 1 <= message_id <= 0xFFFFFFFF:
        raise ValueError("request message ID must be nonzero uint32")
    if len(payload) > MAX_PACKET_BYTES - 34:
        raise ValueError("request exceeds packet budget")
    return (struct.pack("<II", 0, len(payload) + 26)
            + struct.pack(">6I", 81, message_id, 0, opcode, 0, len(payload) + 2)
            + b"\0\0" + payload)


def protocol_upgrade_request(message_id: int,*,backend=None) -> bytes:
    from .control_backend import control_backend
    if control_backend(backend)=='rust':
        from .rust_control import transform
        return build_request(1000,message_id,transform(1,1000))
    return build_request(1000, message_id, _vector(list(OFFERED_PROTOCOLS)))


def negotiated_protocol(packet: Packet, *, response_profile: str,backend=None) -> int:
    if response_profile not in ('revision', 'platform-service'):
        raise ValueError('Unknown protocol response profile')
    if packet.opcode != 1000:
        raise ProtocolError("wrong protocol-upgrade response opcode")
    from .control_backend import control_backend
    if control_backend(backend)=='rust':
        from .rust_control import transform
        version=struct.unpack('<I',transform(2,1000,packet.payload,error=ProtocolError))[0]
    else:
        reader = _Reader(packet.payload)
        version = reader.uint()
        reader.finish()
    if response_profile == 'revision' and version != SUPPORTED_PROTOCOL:
        raise ProtocolError(f"unsupported negotiated protocol {version}")
    return version


def validate_protocol_response(packet: Packet) -> None:
    """Validate a ReVision capture against its pinned protocol version."""
    negotiated_protocol(packet, response_profile='revision')


def authorization_challenge_request(message_id: int,*,backend=None) -> bytes:
    from .control_backend import control_backend
    if control_backend(backend)=='rust':
        from .rust_control import transform,uint_args
        return build_request(1900,message_id,transform(1,1900,uint_args(1001)))
    return build_request(1900, message_id, _uint(1001) + _vector([0]))


def authorization_response(packet: Packet, message_id: int, *, response_profile='revision',backend=None) -> bytes:
    if response_profile not in ('revision', 'platform-service'):
        raise ValueError('Unknown authorization response profile')
    if packet.opcode != 1900:
        raise ProtocolError("wrong authorization-challenge opcode")
    from .control_backend import control_backend
    if control_backend(backend)=='rust':
        from .rust_control import transform
        profile=2 if response_profile=='platform-service' else 3
        return build_request(1911,message_id,transform(4,profile,packet.payload,error=ProtocolError))
    r = _Reader(packet.payload)
    feature, slot = r.uint(), r.uint()
    challenge = r.blob()
    r.finish()
    minimum = 0 if response_profile == 'platform-service' else 1
    if not minimum <= len(challenge) <= 4096:
        raise ProtocolError("unsupported challenge length")
    # The Windows tracker (0x636620) echoes both challenge reply fields and
    # hashes even an empty blob. Preserve the separate ReVision profile.
    if response_profile == 'revision':
        feature, slot = 1001, 0
    digest = hmac.new(_HMAC_KEY, challenge, hashlib.md5).digest()
    return build_request(1911, message_id,
                         _uint(feature) + _uint(slot) + _blob(digest) + _blob(_AUTH_TRAILER))


def validate_device_info(properties: dict[str, str], *, require_reference_server=True) -> None:
    expected = {"/hw/platformtype": "VR4U2P2", "/fw/fwversion": "2.41.0-942e3e4"}
    if require_reference_server:
        expected["/fw/t2serverversion"] = "3.4.0-ee6bcb43"
    for key, value in expected.items():
        if properties.get(key) != value:
            raise ProtocolError(f"unsupported or missing {key}: {properties.get(key)!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="raw concatenated device-to-host USB bytes")
    parser.add_argument("output", type=Path, help="new directory for decoded PGM files")
    parser.add_argument("--length-mode", required=True, choices=("total", "excludes-prefix"))
    args = parser.parse_args(argv)
    framer = PacketFramer(length_mode=args.length_mode)
    args.output.mkdir(parents=True, exist_ok=False)
    count = 0
    with args.capture.open("rb") as f:
        while chunk := f.read(65536):
            for packet in framer.feed(chunk):
                if packet.opcode != 1291 or (packet.message_type != 0x53 and packet.message_id != 0):
                    continue
                image = decode_image(packet)
                image.save_pgm(args.output / f"{count:08d}-{image.side}-{image.timestamp_us}.pgm")
                count += 1
    framer.finish()
    print(f"Decoded {count} image frames; this is offline parsing, not live tracking.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
