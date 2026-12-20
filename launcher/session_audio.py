"""Session-scoped default sink changes. No card, microphone or volume changes."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

NAME = "vrchat-session-linux"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / NAME / "audio.json"


def store(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as file:
        json.dump(data, file)
    try:
        os.replace(file.name, path)
    finally:
        Path(file.name).unlink(missing_ok=True)


def preferences():
    if not CONFIG.exists():
        return False, ""
    settings = json.loads(CONFIG.read_text())
    if not isinstance(settings, dict) or not isinstance(settings.get("sink"), str):
        raise ValueError("Invalid audio preferences.")
    return settings.get("auto") is True, settings["sink"]


def pactl(*args):
    result = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=3)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "PipeWire did not respond.")
    return result.stdout.strip()


def hdmi_devices():
    """Pro Audio omits connector numbers from descriptions. Map ALSA PCM ids."""
    try:
        pcm = Path("/proc/asound/pcm").read_text()
    except OSError:
        return {}
    return {(int(card), int(device)): port for card, device, port in
            re.findall(r"^(\d+)-(\d+): (HDMI \d+) :", pcm, re.M)}


def inventory():
    hdmi = hdmi_devices()
    choices = {}
    for sink in json.loads(pactl("-f", "json", "list", "sinks")):
        name = sink["name"]
        label = sink.get("description") or name
        props = sink.get("properties", {})
        card, device = str(props.get("alsa.card")), str(props.get("alsa.device"))
        if card.isdigit() and device.isdigit():
            port = hdmi.get((int(card), int(device)))
            if port:
                label = f"{port} · {label}"
        choices[name] = label
    return {"choices": choices, "default": pactl("get-default-sink")}


def route(action, record):
    if action == "restore":
        if not record.exists():
            return
        saved = json.loads(record.read_text())
        devices = inventory()
        if devices["default"] != saved["target"]:
            record.unlink()
            return "Output changed elsewhere. Kept the current default."
        target = saved["original"]
        verb = "Restored"
    else:
        auto, target = preferences()
        if action == "start" and not auto:
            return
        devices = inventory()
        verb = "Using"

    choices = devices["choices"]
    if not target or target not in choices or target.startswith("-"):
        raise ValueError("Output unavailable. Refresh the list and choose a connected device.")
    current = devices["default"]
    if current == target:
        return f"Already using {choices[target]}."
    previous = None
    if action != "restore":
        if current not in choices:
            raise ValueError("Cannot determine the previous default output.")
        original = current
        if record.exists():
            previous = json.loads(record.read_text())
            if current == previous["target"]:
                original = previous["original"]
        # Save before switching so interrupted startup can unwind the change.
        store(record, {"original": original, "target": target})
    try:
        pactl("set-default-sink", target)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        # A rejected second switch must not discard the first restore point.
        if action != "restore" and pactl("get-default-sink") == current:
            if previous:
                store(record, previous)
            else:
                record.unlink(missing_ok=True)
        raise
    if pactl("get-default-sink") != target:
        raise RuntimeError("The audio server did not confirm the requested output.")
    if action == "restore":
        record.unlink()
    return f"{verb} {choices[target]}."


if __name__ == "__main__":
    try:
        action = sys.argv[1]
        if action == "list":
            print(json.dumps(inventory()))
        elif action in ("start", "switch", "restore"):
            record = Path(os.environ["RUNTIME_DIRECTORY"]) / ("audio-" + os.environ["INVOCATION_ID"])
            message = route(action, record)
            if message:
                print(message)
        else:
            raise ValueError("Unknown audio action.")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, KeyError) as exc:
        print(str(exc).splitlines()[-1], file=sys.stderr)
        sys.exit(1)
