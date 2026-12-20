"""Offline CRC/packing checks, not observations of headset behavior."""
import unittest
import zlib
import importlib.util
import os
from pathlib import Path
from sranipal_linux.eye_hid import build_keepalive, build_status_request, challenge_crc, parse_status

def bitwise_crc(data, public_seed=0):
    accumulator = public_seed ^ 0xffffffff
    for byte in data:
        accumulator ^= byte
        for _ in range(8):
            accumulator = (accumulator >> 1) ^ (0xedb88320 if accumulator & 1 else 0)
    return accumulator ^ 0xffffffff

def status_report(nonce=b"\x12\x34", status=1):
    data = bytearray(64)
    data[:3] = b"\x03\xd0\x2c"
    data[61] = status
    data[62:] = nonce
    return bytes(data)

class EyeHidTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("unicorn") and importlib.util.find_spec("pefile"),
                         "optional source-instruction verification dependencies absent")
    def test_original_status_request_assembly(self):
        if not os.environ.get("SRANIPAL_ASSET_DIR"):
            raise unittest.SkipTest("Set SRANIPAL_ASSET_DIR for private reference files")
        root=Path(os.environ["SRANIPAL_ASSET_DIR"])
        dll=root/"eye_camera_device/vive_pro_eye/libEChipConnection.dll"
        if not dll.exists():self.skipTest("private source DLL absent")
        path=Path(__file__).resolve().parents[1]/"tools/verify_eye_hid_source.py"
        spec=importlib.util.spec_from_file_location("hid_source",path)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        result=module.verify_status_request_assembly(dll)
        self.assertFalse(result["cold_start_verified"])
        self.assertEqual(len(result["runs"]),2)
        self.assertFalse(result["full_packet_bit_identity_claimed"])

    def test_original_initialized_status_request_fields(self):
        report=build_status_request()
        self.assertEqual(len(report),64)
        self.assertEqual(report[:13],b"\x04\x78\x29\x38\x01"+bytes(7)+b"\x01")
        self.assertEqual(report[13:],bytes(51))

    def test_standard_crc_vector(self):
        self.assertEqual(bitwise_crc(b"123456789"), 0xcbf43926)
        self.assertEqual(zlib.crc32(b"123456789"), 0xcbf43926)

    def test_incremental_original_convention(self):
        for serial in (b"SYNTHETIC", b"123456789", bytes(range(1,255))):
            for nonce in (b"\0\0", b"\x12\x34", b"\xff\xff"):
                self.assertEqual(challenge_crc(serial, nonce), bitwise_crc(serial + nonce))
                self.assertEqual(challenge_crc(serial, nonce),
                                 bitwise_crc(nonce, bitwise_crc(serial)))

    def test_status_offsets_and_redacted_repr(self):
        status = parse_status(status_report(status=7))
        self.assertEqual(status.status, 7)
        self.assertEqual(status.nonce, b"\x12\x34")
        self.assertNotIn("nonce", repr(status))

    def test_keepalive_complete_report_layout(self):
        crc = bitwise_crc(b"SYNTHETIC\x12\x34")
        expected = bytearray(64)
        expected[:4] = b"\x04\x78\x29\x38"
        expected[10] = 8
        expected[47] = (crc >> 25) | 0x80
        expected[48] = (crc >> 17) & 255
        expected[49] = (crc >> 9) & 255
        self.assertEqual(build_keepalive(b"SYNTHETIC", status_report()), bytes(expected))

    def test_reject_malformed_status(self):
        for report in (b"", bytes(63), bytes(64), status_report()+b"\0"):
            with self.assertRaises(ValueError):
                build_keepalive(b"SYNTHETIC", report)
        with self.assertRaises(TypeError):
            parse_status(bytearray(status_report()))

    def test_require_explicit_serial_and_nonce_bytes(self):
        for serial in (b"", b"NUL\0", bytes(1025)):
            with self.assertRaises(ValueError):
                challenge_crc(serial, b"12")
        for nonce in (b"", b"x", b"123"):
            with self.assertRaises(ValueError):
                challenge_crc(b"SYNTHETIC", nonce)
        with self.assertRaises(TypeError):
            challenge_crc("SYNTHETIC", b"12")

if __name__ == "__main__":
    unittest.main()
