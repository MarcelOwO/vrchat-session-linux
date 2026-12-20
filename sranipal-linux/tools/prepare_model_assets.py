#!/usr/bin/env python3
"""Verify and install only the SRanipal eye and lip model data for the current user."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import sys

# Also work from a fresh checkout before installing Python dependencies.
PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))
from sranipal_linux.model_assets import asset_root

MANIFEST = json.loads((PROJECT / "src/sranipal_linux/assets/manifest.json").read_text())


def verify(directory):
    for relative, expected in MANIFEST["files"].items():
        digest = hashlib.sha256()
        with (directory / relative).open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError(f"Unexpected SRanipal model identity: {relative}")


def prepare(source, destination):
    """Publish a complete verified set, without replacing an existing installation."""
    source = Path(source)
    destination = Path(destination).resolve()
    checkout = PROJECT.parent if (PROJECT.parent / "launcher").is_dir() else PROJECT
    if destination.is_relative_to(checkout):
        raise ValueError("Choose a private destination outside the source tree")
    if destination.exists():
        raise FileExistsError(f"Destination already exists: {destination}. Use --check to verify it.")
    verify(source)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".models-", dir=destination.parent) as scratch:
        staging = Path(scratch) / "assets"
        for relative in MANIFEST["files"]:
            target = staging / relative
            target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with (source / relative).open("rb") as src, target.open("xb") as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)
        verify(staging)
        (staging / "manifest.json").write_text(json.dumps(MANIFEST, indent=2) + "\n")
        staging.rename(destination)
    return MANIFEST


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path, help="SRanipal directory containing model/")
    parser.add_argument("destination", nargs="?", type=Path, help="Optional new private directory")
    parser.add_argument("--check", action="store_true", help="Verify installed files without writing")
    args = parser.parse_args()
    if args.check and args.source is not None:
        parser.error("--check uses the configured model location and takes no other arguments")
    if not args.check and args.source is None:
        parser.error("Provide the extracted SRanipal directory or use --check")
    try:
        root = asset_root(args.destination)
        if args.check:
            verify(root)
        else:
            prepare(args.source, root)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Could not prepare SRanipal models. {error}\nSee sranipal-linux/MODELS.md.\n")
    print(f"Verified SRanipal {MANIFEST['runtime_version']} eye and lip models in {root}")


if __name__ == "__main__":
    main()
