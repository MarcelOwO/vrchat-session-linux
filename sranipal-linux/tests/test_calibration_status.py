import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from sranipal_linux.calibration import CalibrationSession
from sranipal_linux.rust_library import default_library
from sranipal_linux.calibration_status import (
    CALIBRATION_RESPONSE_OPCODES, htc_error_from_calibration_response, htc_error_from_stop_restore_response,
    htc_error_from_stream_engine, stream_error_from_calibration_response,
)

class CalibrationStatusTests(unittest.TestCase):
    def test_known_and_default(self):
        self.assertEqual([htc_error_from_stream_engine(i) for i in range(18)],
                         [0,1027,1025,1018,1031,1028,1022,1029,1,1026,-2,1026,13,1030,1021,1017,1032,1005])
        self.assertEqual(htc_error_from_stream_engine(-1),319)
        self.assertEqual(htc_error_from_stream_engine(0xffffffff),319)
    def test_invalid_values(self):
        for value in (True,1.0,None,-(1<<31)-1,1<<32):
            with self.subTest(value=value),self.assertRaises(ValueError):htc_error_from_stream_engine(value)

    def test_device_response_special_case_and_scope(self):
        for opcode in (1060,1070):
            self.assertEqual(htc_error_from_calibration_response(opcode,0),0)
            self.assertEqual(htc_error_from_calibration_response(opcode,0x20000500),1018)
            self.assertEqual(htc_error_from_calibration_response(opcode,0x20000508),1026)
            self.assertEqual(htc_error_from_calibration_response(opcode,0xffffffff),1027)
        for opcode in (1010,1470):
            self.assertEqual(htc_error_from_calibration_response(opcode,0x20000508),1)
        for opcode in (1020,1030,1031,1080,1081):
            self.assertEqual(htc_error_from_calibration_response(opcode,0x20000508),1026)
        self.assertIsNone(htc_error_from_calibration_response(1020,0))
        for opcode,status in ((1100,0),(1060,-1),(1060,True)):
            with self.subTest(opcode=opcode,status=status),self.assertRaises(ValueError):
                htc_error_from_calibration_response(opcode,status)

    def test_stop_restore_device_replies(self):
        for status,expected in ((0,0),(0x20000500,1018),(0x20000508,1026),(17,1027),(0x20000505,1026),(0xffffffff,1027)):
            self.assertEqual(htc_error_from_stop_restore_response(status),expected)
        for invalid in (True,-1,1<<32,1.0,None):
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                htc_error_from_stop_restore_response(invalid)

    def test_reference_and_revision_status_mapping_require_no_calibration_library(self):
        revision = SimpleNamespace(backend='rust', _native=None)
        with patch('sranipal_linux.rust_calibration.library', side_effect=AssertionError):
            for owner in (None, revision, object()):
                self.assertEqual(htc_error_from_calibration_response(1010, 0x20000508, calibration=owner), 1)
                self.assertEqual(stream_error_from_calibration_response(1010, 0x20000508, calibration=owner), 8)
                self.assertEqual(htc_error_from_stop_restore_response(0x20000508, calibration=owner), 1026)
                self.assertEqual(htc_error_from_stream_engine(10, calibration=owner), -2)

    @unittest.skipUnless(default_library().is_file(), 'Build the Rust library to compare SDK status codes')
    def test_live_owner_keeps_its_resolved_library_if_the_environment_changes(self):
        calibration = CalibrationSession(backend='rust')
        self.addCleanup(calibration._release_native)
        with patch.dict(os.environ, SRANIPAL_LINUX_RUST_LIBRARY='/missing/calibration-library.so'):
            self.assertEqual(htc_error_from_calibration_response(1010, 0x20000508, calibration=calibration), 1)
            self.assertEqual(stream_error_from_calibration_response(1010, 0x20000508, calibration=calibration), 8)
            self.assertEqual(htc_error_from_stop_restore_response(0x20000508, calibration=calibration), 1026)
            self.assertEqual(htc_error_from_stream_engine(10, calibration=calibration), -2)

    @unittest.skipUnless(default_library().is_file(), 'Build the Rust library to compare SDK status codes')
    def test_platform_owner_matches_reference_for_wire_statuses_and_stream_engine_errors(self):
        calibration = CalibrationSession(backend='rust')
        self.addCleanup(calibration._release_native)
        wire_statuses = (0, 1, 0xffffffff, *range(0x20000401, 0x2000040c),
                         *range(0x200004ff, 0x20000518))
        for status in wire_statuses:
            with self.subTest(status=hex(status), operation='stop restore'):
                self.assertEqual(htc_error_from_stop_restore_response(status, calibration=calibration),
                                 htc_error_from_stop_restore_response(status))
            for opcode in CALIBRATION_RESPONSE_OPCODES:
                for mapping in (stream_error_from_calibration_response, htc_error_from_calibration_response):
                    with self.subTest(status=hex(status), opcode=opcode, mapping=mapping.__name__):
                        self.assertEqual(mapping(opcode, status, calibration=calibration), mapping(opcode, status))
        for value in (-(1 << 31), -1, *range(20), 0x7fffffff, 0x80000000, 0xffffffff):
            self.assertEqual(htc_error_from_stream_engine(value, calibration=calibration),
                             htc_error_from_stream_engine(value))
        for invalid in (None, True, 1.25, -(1 << 31)-1, 1 << 32):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                htc_error_from_stream_engine(invalid, calibration=calibration)
        for invalid in (True, -1, 1 << 32, 1020.0, 1032, 1071, 1100, 1110):
            for mapping in (stream_error_from_calibration_response, htc_error_from_calibration_response):
                with self.subTest(invalid_opcode=invalid), self.assertRaises(ValueError):
                    mapping(invalid, 0, calibration=calibration)
        for invalid in (None, True, -1, 1.25, 1 << 32):
            with self.subTest(invalid_status=invalid), self.assertRaises(ValueError):
                htc_error_from_stop_restore_response(invalid, calibration=calibration)
            with self.subTest(invalid_status=invalid), self.assertRaises(ValueError):
                htc_error_from_calibration_response(1020, invalid, calibration=calibration)
