"""Summarize same-user SRanipal health without starting or probing hardware."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import stat
import struct
import time

from .dashboard_settings import EyeSettings
from .eye_diagnostics import read_status
from .frames import frame_directory
from .live_readout import DEFAULT_MAX_AGE_NS
from .tobii_status import PROTOCOL_UNAUTHORIZED


_PORT_RECORD = struct.Struct("<8sHH")
_QUERY_TIMEOUT = 0.2


def _state(state, detail, *, age_ns=None, mode=None):
    status = {"state": state, "detail": detail}
    if age_ns is not None:
        status["age_ms"] = age_ns // 1_000_000
    if mode is not None:
        status["mode"] = mode
    return status


def _host_status(directory):
    try:
        root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        return _state("waiting", "Waiting for the Linux SDK host.")
    except OSError:
        return _state("unavailable", "Cannot read the SRanipal runtime directory.")

    try:
        info = os.fstat(root)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            return _state("unavailable", "The SRanipal runtime directory has unexpected permissions.")
        for name in ("eye.ports", "lip.ports"):
            if _valid_port_lease(root, name):
                return _state("listening", "The Linux SDK host has announced its loopback ports.")
        return _state("waiting", "Waiting for the Linux SDK host.")
    finally:
        os.close(root)


def _valid_port_lease(root, name):
    # Match the SDK's discovery rules. A stale record can outlive its owner.
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, dir_fd=root)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022 or info.st_size != _PORT_RECORD.size):
            return False
        record = os.read(fd, _PORT_RECORD.size)
        if len(record) != _PORT_RECORD.size:
            return False
        magic, master, alive = _PORT_RECORD.unpack(record)
        if magic != b"SRPORT01" or not master or not alive or master == alive:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    except OSError:
        return False
    finally:
        os.close(fd)


def _diagnostic(directory, module):
    try:
        return read_status(directory=directory, timeout=_QUERY_TIMEOUT, module=module), None
    except (FileNotFoundError, ConnectionRefusedError):
        return None, _state("waiting", f"Waiting for {module} tracker diagnostics.")
    except TimeoutError:
        return None, _state("unavailable", f"The {module} tracker diagnostics timed out.")
    except (OSError, ValueError):
        return None, _state("unavailable", f"Could not read the {module} tracker diagnostics.")


def _age(stamp, now):
    if type(stamp) is int and 0 < stamp <= now:
        return now - stamp
    return None


def _fresh(age_ns):
    return age_ns is not None and age_ns <= DEFAULT_MAX_AGE_NS


def _channel(snapshot, now, *, label, state_key, stamp, streaming, detail, mode=None):
    state = snapshot.get(state_key)
    age = _age(stamp, now)
    if state == "reconnecting":
        return _state("recovering", f"Reconnecting the {label} tracker.")
    if state == "failed":
        return _state("unavailable", f"The {label} tracker reported a failure.")
    if state == "closed":
        return _state("unavailable", f"The {label} tracker has stopped.")
    if state == streaming:
        if _fresh(age) and _fresh(_age(snapshot.get("snapshot_monotonic_ns"), now)):
            return _state("tracking", detail, age_ns=age, mode=mode)
        if stamp is not None or not _fresh(_age(snapshot.get("snapshot_monotonic_ns"), now)):
            return _state("stale", f"The {label} tracker is no longer reporting fresh frames.", age_ns=age)
    return _state("waiting", f"Waiting for {label} tracking frames.", age_ns=age)


def _eye_status(snapshot, fallback, now):
    try:
        settings = EyeSettings.from_environment().read()
    except (OSError, ValueError):
        return _state("unavailable", "Could not read the eye tracking settings.")
    if os.environ.get("SRANIPAL_LINUX_EYE_ENABLED") == "0" or settings.enabled in (0, 2):
        return _state("disabled", "Eye tracking is off in SRanipal settings.")
    if not settings.accepted:
        return _state("disabled", "Eye tracking requires opt-in in the SRanipal dashboard.")
    if snapshot is None:
        return fallback

    publication = snapshot.get("last_publication")
    if not isinstance(publication, dict):
        publication = {}
    image_stamps = snapshot.get("last_image_update_monotonic_ns_by_eye")
    if snapshot.get("limited_image_subscription_error") == PROTOCOL_UNAUTHORIZED:
        mode = "wearable"
        detail = "Gaze is fresh. The tracker declined camera-based eyelids."
    elif publication.get("association") == "wearable-only":
        mode = "wearable"
        detail = "Wearable gaze and blinks are fresh."
    elif isinstance(image_stamps, list) and len(image_stamps) == 2 and all(
        _fresh(_age(stamp, now)) for stamp in image_stamps
    ):
        mode = "camera"
        detail = "Gaze and eyelid camera frames are fresh."
    else:
        mode = "gaze"
        detail = "Gaze frames are fresh."
    return _channel(
        snapshot, now, label="eye", state_key="service_state",
        stamp=publication.get("publication_complete_monotonic_ns"),
        streaming="streaming", detail=detail, mode=mode,
    )


def _face_status(snapshot, fallback, eye_snapshot, now):
    if snapshot is not None:
        return _channel(
            snapshot, now, label="mouth", state_key="runtime_state",
            stamp=snapshot.get("last_frame_monotonic_ns"), streaming="running",
            detail="Mouth frames are fresh.",
        )

    # A host snapshot can report frame delivery independently of the face
    # producer's optional diagnostic socket.
    host_input = (eye_snapshot or {}).get("facial_input")
    if (isinstance(host_input, dict) and host_input.get("connected") is True
            and _fresh(_age(eye_snapshot.get("snapshot_monotonic_ns"), now))):
        age = _age(host_input.get("last_published_ns"), now)
        delivered = host_input.get("delivered")
        if _fresh(age) and type(delivered) is int and delivered > 0:
            return _state("tracking", "The SDK host is receiving fresh mouth frames.", age_ns=age)
        if age is not None and not _fresh(age):
            return _state("stale", "The SDK host has stopped receiving fresh mouth frames.", age_ns=age)
    return fallback


def tracking_health(directory=None):
    """Return producer and SDK host observations, without opening a device."""
    try:
        root = Path(directory) if directory is not None else frame_directory()
    except RuntimeError:
        unavailable = _state("unavailable", "The SRanipal runtime directory is not configured.")
        return {"schema": 1, "host": unavailable, "eye": unavailable, "face": unavailable}

    host = _host_status(root)
    eye_snapshot, eye_fallback = _diagnostic(root, "eye")
    face_snapshot, face_fallback = _diagnostic(root, "face")
    now = time.monotonic_ns()
    return {
        "schema": 1,
        "host": host,
        "eye": _eye_status(eye_snapshot, eye_fallback, now),
        "face": _face_status(face_snapshot, face_fallback, eye_snapshot, now),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, help="SRanipal runtime directory")
    args = parser.parse_args(argv)
    print(json.dumps(tracking_health(directory=args.directory), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
