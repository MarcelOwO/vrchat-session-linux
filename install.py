#!/usr/bin/env python3
"""Install desktop and systemd user entries for this checkout, without starting VR."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
APP = "vrchat-session-linux"


def home_dir(variable, fallback):
    path = Path(os.environ.get(variable, ""))
    return path if path.is_absolute() else Path.home() / fallback


def generate(launcher, config, data):
    # Both desktop Exec and systemd ExecStart use their own quoting rules.
    # Keep paths with spaces intact and reject command syntax we cannot represent.
    location = str(launcher)
    if any(ch in location for ch in ('"', "\\", "$", "\x60", "%")) or not location.isprintable():
        raise ValueError("Move this checkout to a path without quotes, backslashes, dollar signs, backticks or percent signs.")
    entries = {}
    for name in (APP + ".desktop", "sranipal-linux-tracking.desktop", APP + ".service"):
        directory = config / "systemd/user" if name.endswith(".service") else data / "applications"
        template = (launcher / (name + ".in")).read_text()
        entries[directory / name] = template.replace("@LAUNCHER@", location)
    return entries


def write_file(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        file.write(content)
    try:
        os.chmod(file.name, mode)
        os.replace(file.name, path)
    finally:
        Path(file.name).unlink(missing_ok=True)


def update_rig(path, args):
    """Only update explicitly selected settings. Unknown fields stay local."""
    updates = {key: getattr(args, key) for key in ("profile", "controllers", "trackers", "stations", "manage_stations")
               if getattr(args, key) is not None}
    if not updates:
        return
    if "profile" in updates and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", updates["profile"]):
        raise ValueError("Supply the profile ID from envision --list-profiles.")
    for key in ("controllers", "trackers", "stations"):
        if key in updates and not (0 <= updates[key] <= 2147483647):
            raise ValueError(f"{key} must be a non-negative count")
    if updates.get("stations") == 0:
        raise ValueError("Use --no-manage-stations to skip base station power control.")
    settings = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(settings, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    settings.update(updates)
    if args.discover_stations:
        settings.pop("stations", None)
    write_file(path, json.dumps(settings, indent=2) + "\n", 0o600)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-reload", action="store_true", help="Write entries without contacting systemd")
    parser.add_argument("--profile", help="Envision profile ID")
    parser.add_argument("--controllers", type=int, help="Minimum number of Index controllers")
    parser.add_argument("--trackers", type=int, help="Minimum number of Vive trackers")
    power = parser.add_mutually_exclusive_group()
    power.add_argument("--stations", type=int, help="Require an exact managed station count")
    power.add_argument("--no-manage-stations", action="store_false", dest="manage_stations", default=None,
                       help="Skip Lighthouse power control")
    power.add_argument("--discover-stations", action="store_true", help="Manage all discovered stations")
    args = parser.parse_args()
    if args.discover_stations or args.stations is not None:
        args.manage_stations = True
    config = home_dir("XDG_CONFIG_HOME", ".config")
    data = home_dir("XDG_DATA_HOME", ".local/share")
    try:
        entries = generate(ROOT / "launcher", config, data)
        update_rig(config / APP / "rig.json", args)
        for path, content in entries.items():
            write_file(path, content)
            print(f"Installed {path}")
        if not args.no_reload:
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=30)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Could not finish installation. {error}\n")
    print(f"Local settings directory: {config / APP}")
    print("Keep this checkout in place. Re-run the installer if you move it.")


if __name__ == "__main__":
    main()
