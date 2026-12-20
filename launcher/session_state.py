"""Parse the launcher's append-only event stream, including a reattached session."""
from dataclasses import dataclass, field
import json
import re

STEPS = [
    ("stations", "Base stations", "Wake managed Lighthouses"),
    ("confirm", "Controllers & trackers", "Check the devices you plan to use"),
    ("monado", "Envision", "Check Monado and Xrizer"),
    ("overlay", "WayVR", "Start the OpenXR overlay"),
    ("face", "Face tracking", "SRanipal and VRCFaceTracking"),
    ("game", "VRChat", "Launch through Steam"),
]
INDEX = {key: i for i, (key, _, _) in enumerate(STEPS)}


def clean(text):
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text).rstrip()


def device_label(count, name, minimum=0):
    progress = f"{count} / {minimum}" if minimum else str(count)
    return f"{progress} {name}" + ("" if (minimum or count) == 1 else "s")


@dataclass
class Session:
    id: str = ""
    phase: str = "checking"
    active: bool = False
    stage: int = -1
    station_count: int | None = None
    requirements: tuple[int, int] = (0, 0)
    stations: str = ""
    devices: str = ""
    overlay: str = ""
    overlay_error: str = ""
    audio: str = ""
    restore: bool = False
    error: str = ""
    tracking: dict = field(default_factory=dict)
    handled: list = field(default_factory=list)
    log: str = ""
    output: str = ""

    @classmethod
    def parse(cls, raw):
        data = json.loads(raw)
        fields = ("unit", "result", "id", "log", "events", "output")
        if not isinstance(data, dict) or not all(isinstance(data.get(f), str) for f in fields):
            raise ValueError("Incomplete service status.")
        active = data["unit"] in ("activating", "active", "deactivating", "reloading", "refreshing")
        s = cls(id=data["id"], phase="preflight" if active else "idle", active=active,
                log=data["log"], output=clean(data["output"]), restore=bool(data.get("restore")))
        if active and isinstance(data.get("tracking"), dict):
            s.tracking = data["tracking"]
        station_state = ""
        detected = None
        code = None
        for line in data["events"].splitlines():
            if not line.startswith("@vrchat "):
                continue
            key, _, value = line[8:].partition(" ")
            if key == "phase":
                s.phase = value
                s.stage = INDEX.get(value, s.stage)
            elif key == "station_count" and re.fullmatch(r"\d+", value):
                s.station_count = int(value)
            elif key == "stations" and value in ("awake", "asleep"):
                station_state = value
            elif key == "requirements" and re.fullmatch(r"\d+ \d+", value):
                s.requirements = tuple(map(int, value.split()))
            elif key == "devices" and re.fullmatch(r"\d+ \d+", value):
                detected = tuple(map(int, value.split()))
            elif key == "overlay":
                s.overlay = value
            elif key == "overlay_error":
                s.overlay_error = "" if value == "clear" else value
            elif key == "audio":
                s.audio = value
            elif key == "handled":
                s.handled.append(value)
            elif key == "error":
                s.error = value
            elif key == "exit":
                code = value
        if s.station_count == 0:
            s.stations = "Power management off"
        elif station_state:
            s.stations = (f"{s.station_count} of {s.station_count} {station_state}"
                          if s.station_count else f"All managed stations {station_state}")
        elif s.station_count:
            awake = {line for line in s.output.splitlines() if line.endswith(": confirmed awake")}
            s.stations = f"{min(len(awake), s.station_count)} of {s.station_count} awake"
        if detected:
            s.devices = " · ".join(device_label(count, name, minimum) for count, name, minimum in
                                   zip(detected, ("controller", "tracker"), s.requirements))
        if data["unit"] == "deactivating":
            s.phase = "stopping"
        elif not active and (s.id or data["unit"] == "failed"):
            if data["unit"] != "failed" and code in ("0", "143"):
                s.phase = "complete"
            else:
                s.phase = "failed"
                s.error = s.error or "Cleanup was not confirmed. Check Diagnostics for details."
        return s

    def acknowledged(self, previous, command):
        if self.id != previous.id:
            return True
        if command == "start":
            return self.active
        if not self.active or self.phase == "stopping":
            return True
        if command == "confirm":
            return self.phase != "confirm"
        return len(self.handled) > len(previous.handled) and command in self.handled[len(previous.handled):]

    def required_devices(self):
        return " and ".join(device_label(count, name) for count, name in
                            zip(self.requirements, ("controller", "tracker")) if count)

    def headline(self):
        if self.phase == "confirm":
            devices = self.required_devices() or "the devices you plan to use"
            return "Power on your devices", f"Turn on {devices} and check the power LEDs before continuing."
        if self.phase == "running":
            if self.overlay_error:
                return "VRChat is running", self.overlay_error
            if self.overlay == "unavailable":
                return "VRChat is running", "WayVR stopped. You can start it again below."
            return "VRChat is running", "Close the game or end the session here to shut down."
        if self.phase == "stopping":
            return "Ending session", "Closing apps and restoring session settings."
        if self.phase == "complete":
            return "Session ended", "You can start another session when you’re ready."
        if self.phase == "failed":
            return "Session needs attention", self.error
        if self.phase == "checking":
            return "Checking session", "Connecting to your session service…"
        if self.active:
            if self.stage >= 0:
                return STEPS[self.stage][1], STEPS[self.stage][2] + "…"
            return "Preparing session", "Checking the launcher and SteamVR…"
        return "Ready to start", "You’ll be prompted to power on your controllers and trackers."

    def step(self, key, detail):
        i = INDEX[key]
        live = self.active and self.phase != "stopping"
        status = "idle"
        if self.phase == "failed" and i == self.stage:
            status = "error"
        elif live:
            if i < self.stage or self.phase == "running":
                status = "done"
            elif i == self.stage:
                status = "current"
        if key == "stations" and self.stations:
            detail = self.stations
            if self.station_count == 0:
                status = "idle"
        if key == "confirm" and (live or self.phase == "failed"):
            detail = self.required_devices() or detail
        if key == "monado" and self.devices and (live or self.phase == "failed"):
            detail = self.devices
        if key == "overlay" and live and self.overlay:
            detail = {"running": "Running on OpenXR", "external": "Started outside this session",
                      "unavailable": "Overlay unavailable", "restarting": "Restarting…"}.get(self.overlay, detail)
            if self.overlay == "unavailable" or self.overlay_error:
                status = "error"
            elif self.overlay == "restarting":
                status = "current"
        return detail, status
