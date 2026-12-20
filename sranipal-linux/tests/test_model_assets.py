"""Portable model setup uses synthetic files only, with no tracking hardware."""
import hashlib
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

from sranipal_linux.model_assets import asset_root


PROJECT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', sys.path.copy()):
    INSTALLER = runpy.run_path(str(PROJECT / "tools/prepare_model_assets.py"))


class ModelAssetsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        env = patch.dict(os.environ, {"HOME": str(self.root)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_external_locations_and_precedence(self):
        default = self.root / ".local/share/sranipal-linux/assets"
        self.assertEqual(asset_root(), default)
        os.environ["XDG_DATA_HOME"] = "relative"
        self.assertEqual(asset_root(), default)
        os.environ["XDG_DATA_HOME"] = str(self.root / "xdg")
        self.assertEqual(asset_root(), self.root / "xdg/sranipal-linux/assets")
        os.environ["SRANIPAL_LINUX_ASSETS"] = str(self.root / "custom")
        self.assertEqual(asset_root(), self.root / "custom")
        self.assertEqual(asset_root(self.root / "explicit"), self.root / "explicit")
        os.environ["SRANIPAL_LINUX_ASSETS"] = "relative"
        with self.assertRaisesRegex(ValueError, "absolute"):
            asset_root()

    def fixture(self):
        source = self.root / "source"
        entries = {}
        for name in INSTALLER["MANIFEST"]["files"]:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            data = name.encode()
            path.write_bytes(data)
            entries[name] = hashlib.sha256(data).hexdigest()
        (source / "other-file").write_bytes(b"unrelated")
        return source, entries

    def test_install_checks_files_excludes_extras_and_preserves_existing_data(self):
        source, files = self.fixture()
        target = asset_root()
        with patch.dict(INSTALLER["MANIFEST"], files=files):
            INSTALLER["prepare"](source, target)
            INSTALLER["verify"](target)
            self.assertFalse((target / "other-file").exists())
            with self.assertRaises(FileExistsError):
                INSTALLER["prepare"](source, target)
            (target / next(iter(files))).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "identity"):
                INSTALLER["verify"](target)

    def test_incomplete_or_invalid_source_leaves_no_install(self):
        source, files = self.fixture()
        target = asset_root()
        with patch.dict(INSTALLER["MANIFEST"], files=files):
            path = source / next(reversed(files))
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "identity"):
                INSTALLER["prepare"](source, target)
            self.assertFalse(target.exists())
            path.unlink()
            with self.assertRaises(FileNotFoundError):
                INSTALLER["prepare"](source, target)
            self.assertFalse(target.exists())

    def test_source_tree_is_never_an_install_destination(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            INSTALLER["prepare"](self.root, PROJECT / "src/sranipal_linux/assets")
