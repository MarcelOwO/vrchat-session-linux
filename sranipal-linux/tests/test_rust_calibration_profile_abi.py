"""Offline calibration profile interoperability and ownership at the C boundary."""
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux import rust_calibration_profile as native
from sranipal_linux.calibration_results import CalibrationArchive, MAX_BLOB_BYTES
from sranipal_linux.rust_calibration import RustCalibrationTransaction
from sranipal_linux.rust_library import default_library


@unittest.skipUnless(default_library().is_file(), 'Build the Rust calibration profile library')
class CalibrationProfileAbiTests(unittest.TestCase):
    def test_c_visitor_reads_one_snapshot_across_a_reentrant_replace(self):
        source = r"""
#include "sranipal_calibration_profile.h"
#include <assert.h>
#include <string.h>

typedef struct srl_profile_bytes Bytes;
static Bytes field(const char *s) { return (Bytes){(const uint8_t *)s, strlen(s)}; }
static int32_t visit(const struct srl_profile_record *record, void *context) {
    struct srl_profile_error error;
    assert(record->has_id == 1 && record->profile_id == 42 && record->metadata.len == 0);
    assert(record->identity.len == 5 && !memcmp(record->identity.data, "unitA", 5));
    assert(!srl_profile_save(field(context), field("unitA"), field("new"), 1, 43, 1, &error));
    assert(record->blob.len == 3 && !memcmp(record->blob.data, "old", 3));
    return 0;
}
static int32_t second(const struct srl_profile_record *record, void *context) {
    (void)context;
    assert(record->profile_id == 43 && !memcmp(record->blob.data, "new", 3));
    return 1;
}
int main(int argc, char **argv) {
    assert(argc == 2 && srl_profile_abi_version() == 1);
    struct srl_profile_error error;
    Bytes path = field(argv[1]), serial = field("unitA"), none = {NULL, 0};
    assert(!srl_profile_save(path, serial, field("old"), 1, 42, 0, &error));
    assert(!srl_profile_load(SRL_PROFILE_ARCHIVE_FILE, path, serial, 1, visit, argv[1], &error));
    assert(srl_profile_load(SRL_PROFILE_ARCHIVE_FILE, path, none, 0, second, NULL, &error) == 4);
    uint32_t apply = 7;
    assert(srl_profile_stop(1, 42, 43, serial, 1, 42, serial, &apply, &error) == 2 && apply == 7);
    assert(error.text[0] && error.os_errno == 0);
    assert(!srl_profile_stop(1, 42, 43, serial, 1, 43, serial, &apply, &error) && apply == 1);
    assert(srl_profile_startup(43, 43) == SRL_PROFILE_UNCHANGED);
    assert(srl_profile_startup(42, 0) == SRL_PROFILE_START_STOP);
    assert(srl_profile_startup(42, 43) == SRL_PROFILE_APPLY);
    return 0;
}
"""
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'profile'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', str(root/'rust/include'),
                            '-x', 'c', '-', '-x', 'none', str(default_library()), '-o', str(program)],
                           input=source, text=True, check=True)
            subprocess.run([program, str(Path(folder) / 'archive')], check=True)

    def test_os_errors_and_native_byte_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.fsencode(directory) + b'/raw-\xff'
            item = CalibrationArchive('ü\0🎲', b'\xfa\0abc\xff', 0)
            with self.assertRaises(FileNotFoundError) as caught:
                native.load_archive(path)
            self.assertEqual(caught.exception.filename, path)
            native.save_archive(item, path)
            self.assertEqual(native.load_archive(path, bound=True, device_identity=item.device_identity), item)
            self.assertEqual(CalibrationArchive.load_bound(os.fsdecode(path)), item)
            with self.assertRaises(FileExistsError):
                native.save_archive(item, path)
            with self.assertRaisesRegex(ValueError, 'identity mismatch'):
                native.load_archive(path, device_identity='other')
            with self.assertRaises(IsADirectoryError):
                native.load_archive(directory)
            with self.assertRaises(ValueError):
                native.load_archive(path + b'\0')

    def test_windows_memory_and_file_keep_raw_metadata_and_external_id(self):
        meta, payload = b'\x01\0\xff\x00', b'\x00\x12\x34\x00'
        raw = struct.pack('<I', len(meta)) + meta + struct.pack('<II', 4 + len(payload), 0xffffffff) + payload
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'windows.cal'
            path.write_bytes(raw)
            before = native.decode_windows(raw, device_identity='A')
            self.assertEqual(native.load_windows(path, device_identity='A'), before)
            self.assertEqual((before.metadata, before.archive, before.profile_id),
                             (meta, CalibrationArchive('A', payload), 0xffffffff))
            self.assertIs(native.restore_blob(0, before.profile_id, before.archive, 'A'), before.archive.blob)
            with self.assertRaisesRegex(ValueError, 'does not match device identity'):
                native.restore_blob(0, before.profile_id, before.archive, 'B')

    def test_largest_serial_metadata_and_opaque_blob_reach_python_intact(self):
        from sranipal_linux.windows_calibration_profile import MAX_METADATA

        serial = '🎲' * 512
        blob = b'x' * (MAX_BLOB_BYTES - 1) + b'\xff'
        metadata = b'\x01' + b'\x00' * (MAX_METADATA - 1)
        raw = struct.pack('<I', len(metadata)) + metadata + struct.pack('<II', len(blob) + 4, 9) + blob
        imported = native.decode_windows(raw, device_identity=serial)
        self.assertEqual((imported.metadata, imported.archive.device_identity, imported.archive.blob),
                         (metadata, serial, blob))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'largest.json'
            item = CalibrationArchive(serial, blob, imported.profile_id)
            native.save_archive(item, path)
            self.assertEqual(native.load_archive(path, device_identity=serial, bound=True), item)

    def test_profile_abi_does_not_resolve_another_library_after_session_creation(self):
        owner = RustCalibrationTransaction(1.)
        self.addCleanup(owner.close)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,
                SRANIPAL_LINUX_RUST_LIBRARY=str(Path(directory) / 'missing.so')):
            path = Path(directory) / 'cal'
            reference = CalibrationArchive('A', b'old', 42)
            native.save_archive(reference, path, owner=owner)
            self.assertEqual(native.load_archive(path, owner=owner), reference)
            self.assertEqual(native.startup_profile_action(9, 42, owner=owner), 'apply')
            self.assertIs(native.restore_blob(9, 42, reference, 'A', owner=owner), reference.blob)

    def test_zero_profile_needs_no_device_id_on_either_backend(self):
        from types import SimpleNamespace

        from sranipal_linux.calibration import CalibrationSession
        tracker = SimpleNamespace(device_calibration_profile_id=None)
        archive = CalibrationArchive('unit-A', b'saved', 0)
        plan = archive.restore_plan(tracker)
        self.assertIsNone(plan.device_profile_id)
        for backend in ('python', 'rust'):
            with self.subTest(backend=backend):
                session = CalibrationSession(backend=backend)
                self.assertIsNone(plan.blob_for('unit-A', calibration=session))
        with self.assertRaisesRegex(ValueError, 'No device calibration profile ID observed'):
            CalibrationArchive('unit-A', b'saved', 1).restore_plan(tracker)

    def test_callback_failure_reaches_original_caller(self):
        raw = struct.pack('<I', 1) + b'\x01' + struct.pack('<II', 5, 1) + b'x'
        with patch('sranipal_linux.calibration_results.CalibrationArchive', side_effect=ValueError('callback error')):
            with self.assertRaisesRegex(ValueError, 'callback error'):
                native.decode_windows(raw, device_identity='A')
