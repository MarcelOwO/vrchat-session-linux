"""Exercise the public host calibration ABI without a tracker or device I/O."""
from concurrent.futures import ThreadPoolExecutor
import ctypes as C
from pathlib import Path
import struct
import subprocess
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from sranipal_linux import rust_calibration
from sranipal_linux.calibration import CalibrationError, CalibrationReply, InvalidProfileRead
from sranipal_linux.calibration_results import MAX_BLOB_BYTES
from sranipal_linux.rust_calibration import RustCalibrationTransaction, _library, _ReplyInfo, library
from sranipal_linux.rust_library import default_library
from sranipal_linux.tobii_commands import TobiiCommand


class CalibrationAbiTests(unittest.TestCase):
    def test_c_header_sizing_identity_device_status_and_closed_handle(self):
        source = r"""
#include <assert.h>
#include <stdint.h>
#include <string.h>
#include "sranipal_calibration.h"

int main(void) {
    struct srl_calibration_mapped_status mapped = {99,99,99};
    assert(srl_calibration_htc_from_stream_error(10) == -2);
    assert(srl_calibration_htc_from_stream_error(UINT32_MAX) == 319);
    assert(srl_calibration_htc_from_stop_restore(0x20000508) == 1026);
    assert(srl_calibration_response_status(1100, 0, &mapped) == 1 && mapped.has_result == 99);
    assert(srl_calibration_response_status(1060, 0, NULL) == 1);
    assert(srl_calibration_response_status(1020, 0, &mapped) == 0 && !mapped.has_result);
    assert(srl_calibration_response_status(1010, 0x20000508, &mapped) == 0 && mapped.has_result);
    assert(mapped.stream_error == 8 && mapped.htc_error == 1);
    assert(srl_calibration_response_status(1060, 0x20000508, &mapped) == 0 && mapped.has_result);
    assert(mapped.stream_error == 9 && mapped.htc_error == 1026);

    uint64_t id = 0;
    uint32_t next_id = 0;
    size_t length = 0;
    uint8_t data[32] = {0};
    uint8_t profile[] = {21,0,0,0,7,0,0,0,3,1,0,3};
    struct srl_calibration_snapshot snap = {0};
    struct srl_calibration_outcome outcome = {0};
    struct srl_calibration_reply reply = {0};

    assert(srl_calibration_create(-3, &id) == 10 && id == 0);
    assert(srl_calibration_create(5, &id) == 0 && id != 0);
    assert(srl_calibration_candidate(id, SRL_CAL_RETRIEVE, &next_id) == 0 && next_id == 1);
    assert(srl_calibration_begin(id, SRL_CAL_RETRIEVE, 1100, 2, 1, NULL, 0, 12) == 10);
    assert(srl_calibration_begin(id, SRL_CAL_RETRIEVE, 1100, 1, 1, NULL, 0, 12) == 0);
    assert(srl_calibration_reply_for(id, 1, 1100, NULL, 0, &reply) == 0 && !reply.completed);
    assert(srl_calibration_snapshot(id, &snap) == 0 && snap.state == SRL_CAL_WAITING
           && snap.deadline == 17 && snap.operation == SRL_CAL_RETRIEVE && snap.next_id == 2);
    assert(srl_calibration_accept(id, 1, 1100, 0, profile, sizeof(profile), 13, NULL) == 1);
    assert(srl_calibration_accept(id, 1, 1100, 0, (uint8_t *)&outcome, sizeof(outcome),
                                  13, &outcome) == 1);
    assert(srl_calibration_accept(id, 1, 1100, 0, profile, sizeof(profile), 13, &outcome) == 0);
    assert(outcome.kind == SRL_CAL_BLOB);
    assert(srl_calibration_result_blob(id, (uint8_t *)&length, sizeof(length), &length) == 1);
    assert(srl_calibration_result_blob(id, NULL, 0, &length) == 2 && length == 3);
    assert(srl_calibration_result_blob(id, data, 2, &length) == 2 && data[0] == 0);
    assert(srl_calibration_result_blob(id, data, sizeof(data), &length) == 0 && length == 3);
    assert(memcmp(data, profile + 9, 3) == 0);
    assert(srl_calibration_reply_for(id, 1, 1100, NULL, 0, &reply) == 2);
    assert(reply.completed && reply.status == 0 && reply.length == sizeof(profile));
    assert(srl_calibration_reply_for(id, 1, 1100, data, sizeof(data), &reply) == 0);
    assert(memcmp(data, profile, sizeof(profile)) == 0);
    assert(srl_calibration_snapshot(id, &snap) == 0 && snap.has_last_reply && !snap.operation);

    assert(srl_calibration_begin(id, SRL_CAL_START, 1010, 99, 0, NULL, 0, 20) == 0);
    assert(srl_calibration_accept(id, 99, 1010, UINT32_MAX, profile, 2, 21, &outcome) == 0);
    assert(outcome.kind == SRL_CAL_DEVICE_ERROR && outcome.value == UINT32_MAX);
    assert(srl_calibration_reply_for(id, 99, 1010, data, sizeof(data), &reply) == 0);
    assert(reply.completed && reply.status == UINT32_MAX && reply.length == 2 && data[0] == 21);
    assert(srl_calibration_snapshot(id, &snap) == 0 && snap.state == SRL_CAL_IDLE && snap.next_id == 2);

    assert(srl_calibration_begin(id, SRL_CAL_RETRIEVE, 1100, 2, 1, NULL, 0, 30) == 0);
    assert(srl_calibration_transport_failed(id, (const uint8_t *)"read stopped", 12) == 0);
    assert(srl_calibration_reply_for(id, 2, 1100, NULL, 0, &reply) == 17);
    assert(srl_calibration_last_error(NULL, 0, &length) == 2 && length == 12);
    assert(srl_calibration_last_error(data, sizeof(data), &length) == 0);
    assert(memcmp(data, "read stopped", length) == 0);
    assert(srl_calibration_disconnect(id) == 0);
    assert(srl_calibration_snapshot(id, &snap) == 0 && snap.generation == 1 &&
           snap.state == SRL_CAL_DISCONNECTED && !snap.has_last_reply);
    assert(srl_calibration_close(id) == 0 && srl_calibration_close(id) == 0);
    assert(srl_calibration_candidate(id, SRL_CAL_START, &next_id) == 4);
    return 0;
}
"""
        include = Path(__file__).resolve().parents[1] / 'rust/include'
        with tempfile.TemporaryDirectory() as directory:
            program = Path(directory) / 'calibration'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', str(include),
                            '-x', 'c', '-', '-x', 'none', str(default_library()), '-o', str(program)],
                           input=source, check=True, text=True, capture_output=True)
            subprocess.run([program], check=True, capture_output=True)

    def test_only_one_thread_accepts_a_reply(self):
        session = RustCalibrationTransaction(5)
        try:
            command = TobiiCommand(1010, session.candidate('start'))
            session.begin('start', command, automatic=True, now=0)
            reply = CalibrationReply(1, 1010, 0)

            def attempt(_):
                try:
                    return session.accept(reply, 1).status
                except CalibrationError as error:
                    self.assertIn('No calibration request is pending', str(error))
                    return None

            with ThreadPoolExecutor(max_workers=4) as pool:
                outcomes = list(pool.map(attempt, range(8)))
            self.assertEqual(outcomes.count(0), 1)
            self.assertEqual(outcomes.count(None), 7)
            self.assertEqual(session.snapshot().state, 'active')
        finally:
            session.close()
        with self.assertRaisesRegex(RuntimeError, 'closed'):
            session.snapshot()

    def test_original_read_failure_detail_and_identity_survive_sizing(self):
        session = RustCalibrationTransaction(5)
        self.addCleanup(session.close)
        command = TobiiCommand(1100, 492)
        session.begin('retrieve', command, automatic=False, now=0)
        detail = 'USB profile read interrupted\0' + 'ß' * 700
        session.transport_failed(detail)
        self.assertEqual(session.failed_read(), (492, 1100, detail))
        with self.assertRaises(CalibrationError) as caught:
            session.reply_for(492, 1100)
        self.assertEqual(str(caught.exception), detail)

    def test_largest_profile_and_oversized_correlated_read(self):
        session = RustCalibrationTransaction(5)
        self.addCleanup(session.close)
        maximum = bytes([0, 240]) * (MAX_BLOB_BYTES // 2) + bytes(MAX_BLOB_BYTES % 2)
        payload = struct.pack('>BII', 0x15, 4 + len(maximum), len(maximum)) + maximum

        session.begin('retrieve', TobiiCommand(1100, 1), automatic=True, now=0)
        self.assertFalse(session.reply_completed(1, 1100))
        reply = CalibrationReply(1, 1100, 0, payload)
        self.assertEqual(session.accept(reply, 1).blob, maximum)
        self.assertTrue(session.reply_completed(1, 1100))
        self.assertEqual(session.reply_for(1, 1100), reply)

        session.begin('retrieve', TobiiCommand(1100, 2), automatic=True, now=2)
        with self.assertRaises(InvalidProfileRead):
            session.accept(CalibrationReply(2, 1100, 0, payload + b'x'), 3)
        self.assertEqual(session.snapshot().state, 'idle')
        self.assertFalse(session.snapshot().has_last_reply)
        self.assertEqual(session.failed_read()[:2], (2, 1100))

    def test_caller_threads_retain_independent_error_details(self):
        lib = library()
        barrier = Barrier(2)

        def fail_read(index):
            session = RustCalibrationTransaction(5)
            try:
                session.begin('retrieve', TobiiCommand(1100, 1), automatic=True, now=0)
                detail = f'read error on thread {index}'
                session.transport_failed(detail)
                # Hold both threads between the failing ABI call and copying
                # its detail; a process-global error buffer would lose one.
                self.assertEqual(lib.srl_calibration_reply_for(
                    session._handle, 1, 1100, None, 0, C.byref(_ReplyInfo())), 17)
                barrier.wait(timeout=4)
                buffer = C.create_string_buffer(64)
                length = C.c_size_t()
                self.assertEqual(lib.srl_calibration_last_error(buffer, len(buffer), C.byref(length)), 0)
                self.assertEqual(buffer[:length.value], detail.encode())
            finally:
                session.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(fail_read, range(2)))

    def test_subclass_payload_normalization_preserves_the_buffer(self):
        class ProfileBytes(bytes):
            pass

        raw = b'profile\0bytes'
        self.assertIs(rust_calibration._wire_payload(raw, 'invalid'), raw)
        normalized = rust_calibration._wire_payload(ProfileBytes(raw), 'invalid')
        self.assertIs(type(normalized), bytes)
        self.assertEqual(normalized, raw)

    def test_status_projections_use_the_session_library(self):
        session = RustCalibrationTransaction(5)
        self.addCleanup(session.close)
        with patch.object(rust_calibration, 'library', side_effect=AssertionError('changed library')):
            self.assertEqual(rust_calibration.htc_error_from_stream_engine(10, owner=session), -2)
            self.assertIsNone(rust_calibration.stream_error_from_calibration_response(1020, 0, owner=session))
            self.assertEqual(rust_calibration.htc_error_from_calibration_response(
                1010, 0x20000508, owner=session), 1)
            self.assertEqual(rust_calibration.htc_error_from_stop_restore_response(
                0x20000508, owner=session), 1026)

    def test_stale_configured_library_reports_required_rebuild(self):
        with patch('sranipal_linux.rust_calibration.load_library', return_value=object()):
            with self.assertRaisesRegex(RuntimeError, 'ABI is missing.*Rebuild sranipal-ffi'):
                _library('old-calibration-library')


if __name__ == '__main__':
    unittest.main()
