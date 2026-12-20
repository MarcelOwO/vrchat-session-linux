"""Rust library selection on repeated decoder calls."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.rust_library import default_library


class RustLibraryPathTests(unittest.TestCase):
    def test_packaged_path_needs_no_filesystem_lookup_after_first_use(self):
        expected = Path(__file__).resolve().parents[1] / 'rust/target/release/libsranipal_ffi.so'
        with patch.dict(os.environ, SRANIPAL_LINUX_RUST_LIBRARY=''):
            self.assertEqual(default_library(), expected)
            with patch.object(Path, 'resolve', side_effect=AssertionError('repeated library lookup')):
                self.assertEqual(default_library(), expected)

    def test_relative_override_follows_working_directory_until_removed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, SRANIPAL_LINUX_RUST_LIBRARY=''):
            packaged = default_library()
            root = Path(tmp).resolve()
            other = root / 'other'
            other.mkdir()
            previous = Path.cwd()
            try:
                os.environ['SRANIPAL_LINUX_RUST_LIBRARY'] = 'custom.so'
                for directory in (root, other):
                    os.chdir(directory)
                    self.assertEqual(default_library(), directory / 'custom.so')
                del os.environ['SRANIPAL_LINUX_RUST_LIBRARY']
                self.assertEqual(default_library(), packaged)
            finally:
                os.chdir(previous)
