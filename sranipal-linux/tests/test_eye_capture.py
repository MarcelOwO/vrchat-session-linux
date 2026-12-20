"""Synthetic contract tests, not observations from a physical tracker."""

from pathlib import Path
import struct
import tempfile
import unittest

from sranipal_linux.eye_capture import (
    Packet, PacketFramer, ProtocolError, authorization_response, build_request,
    decode_image, protocol_upgrade_request, validate_device_info,
    validate_protocol_response,
)


def typed(value, marker=2):
    return struct.pack(">BII", marker, 4, value)


def make_image(side=0, pixels=None):
    pixels = bytes(range(256)) * 156 + bytes(range(64)) if pixels is None else pixels
    timestamp = struct.pack(">BIq", 6, 8, 123456)
    region = typed(0x20100, 5) + typed(0) + typed(0x932C8, 5)
    region += typed(side) + typed(0, 3) + typed(0, 3) + typed(0) * 6
    blob = struct.pack(">BII", 0x15, len(pixels) + 4, len(pixels)) + pixels
    payload = typed(0x30BB8, 5)
    for column, data in ((1, timestamp), (8, region), (15, blob)):
        payload += typed(0x20BB9, 5) + typed(column) + data
    return Packet(0, 81, 0, 1291, payload, b"\0\0")


class EyeCaptureTest(unittest.TestCase):
    def test_fragmented_coalesced_request_framing(self):
        a = protocol_upgrade_request(1)
        b = build_request(1420, 2)
        f = PacketFramer(length_mode="excludes-prefix")
        found = []
        for byte in a[:30]:
            found += f.feed(bytes([byte]))
        found += f.feed(a[30:] + b)
        f.finish()
        self.assertEqual([(p.opcode, p.message_id) for p in found], [(1000, 1), (1420, 2)])
        self.assertEqual(struct.unpack_from("<I", a, 4)[0], len(a) - 8)

    def test_total_receive_framing_explicit(self):
        raw = bytearray(build_request(1420, 3))
        struct.pack_into("<I", raw, 4, len(raw))
        f = PacketFramer(length_mode="total")
        self.assertEqual(f.feed(raw)[0].opcode, 1420)
        f.finish()

    def test_invalid_and_truncated_lengths(self):
        for length in (0, 31, 1048577, 0xFFFFFFFF):
            f = PacketFramer(length_mode="total")
            with self.assertRaises(ProtocolError):
                f.feed(struct.pack("<II", 0, length))
        f = PacketFramer(length_mode="excludes-prefix")
        f.feed(build_request(1420, 1)[:-1])
        with self.assertRaises(ProtocolError):
            f.finish()

    def test_payload_length_checked(self):
        raw = bytearray(build_request(1420, 1))
        struct.pack_into(">I", raw, 28, 3)
        with self.assertRaises(ProtocolError):
            PacketFramer(length_mode="excludes-prefix").feed(raw)

    def test_two_images_and_pgm_no_overwrite(self):
        for side, expected in ((0, "left"), (1, "right")):
            image = decode_image(make_image(side))
            self.assertEqual((image.side, image.timestamp_us, len(image.pixels)),
                             (expected, 123456, 40000))
            with tempfile.TemporaryDirectory() as d:
                out = Path(d) / "frame.pgm"
                image.save_pgm(out)
                self.assertEqual(out.read_bytes(), b"P5\n200 200\n255\n" + image.pixels)
                with self.assertRaises(FileExistsError):
                    image.save_pgm(out)

    def test_bad_image_payloads_fail_closed(self):
        for count in (0, 39999, 40001):
            with self.assertRaises(ProtocolError):
                decode_image(make_image(pixels=bytes(count)))
        packet = make_image()
        for payload in (packet.payload[:-1], packet.payload + b"\0"):
            with self.assertRaises(ProtocolError):
                decode_image(Packet(0, 81, 0, 1291, payload, b"\0\0"))

    def test_version_rejected(self):
        validate_protocol_response(Packet(0, 81, 1, 1000, typed(65544), b"\0\0"))
        with self.assertRaises(ProtocolError):
            validate_protocol_response(Packet(0, 81, 1, 1000, typed(65543), b"\0\0"))
        with self.assertRaises(ProtocolError):
            validate_device_info({})

    def test_auth_builder_is_offline(self):
        challenge = b"synthetic-challenge"
        payload = typed(1001) + typed(0) + struct.pack(">BII", 0x15, len(challenge)+4,
                                                    len(challenge)) + challenge
        response = authorization_response(Packet(0, 81, 1, 1900, payload, b"\0\0"), 2)
        decoded = PacketFramer(length_mode="excludes-prefix").feed(response)[0]
        self.assertEqual((decoded.opcode, decoded.message_id), (1911, 2))
        self.assertEqual(len(decoded.payload), 68)

    def test_revision_keeps_reference_challenge_behavior(self):
        from sranipal_linux.eye_capture import _blob
        packet = Packet(0, 81, 1, 1900, typed(77)+typed(3)+_blob(b'challenge'), b'\0\0')
        decoded = PacketFramer(length_mode='excludes-prefix').feed(authorization_response(packet, 2))[0]
        self.assertEqual(decoded.payload[:18], typed(1001)+typed(0))
        empty = Packet(0, 81, 1, 1900, typed(77)+typed(3)+_blob(b''), b'\0\0')
        with self.assertRaises(ProtocolError):
            authorization_response(empty, 2)
        with self.assertRaises(ValueError):
            authorization_response(packet, 2, response_profile='unknown')


if __name__ == "__main__":
    unittest.main()
