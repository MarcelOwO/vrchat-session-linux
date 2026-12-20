#!/usr/bin/env python3
"""Read-only Linux host diagnostic for VIVE Pro Eye enumeration/status.

Run outside the coding-agent sandbox. Default: sysfs only. --read-hid opens
matching HTC 0bb4:0309 hidraw nodes O_RDONLY|O_NONBLOCK for at most two seconds
total. No writes/ioctls, serial strings, complete reports or nonce bytes.
"""

import argparse
from collections import Counter
import errno
import json
import os
from pathlib import Path
import select
import sys
import time


def discover(sysfs=Path("/sys")):
    result = {"usb": [], "htc_hid": [], "discovery_errors": []}
    for d in sorted((sysfs / "bus/usb/devices").glob("*")):
        try:
            vendor = (d / "idVendor").read_text().strip().lower()
            product = (d / "idProduct").read_text().strip().lower()
        except FileNotFoundError:
            continue
        except OSError as e:
            result["discovery_errors"].append({"sysfs_node": d.name, "errno": e.errno})
            continue
        if (vendor, product) in (("0bb4", "0309"), ("2104", "020f")):
            result["usb"].append({"sysfs_node": d.name, "vid_pid": f"{vendor}:{product}"})
    for node in sorted((sysfs / "class/hidraw").glob("hidraw*")):
        try:
            fields = dict(line.split("=", 1) for line in
                          (node / "device/uevent").read_text().splitlines() if "=" in line)
            identity = fields.get("HID_ID", "").split(":")
            if len(identity) != 3:
                continue
            if (int(identity[1], 16), int(identity[2], 16)) == (0x0BB4, 0x0309):
                result["htc_hid"].append({"node": f"/dev/{node.name}", "vid_pid": "0bb4:0309"})
        except OSError as e:
            result["discovery_errors"].append({"sysfs_node": node.name, "errno": e.errno})
        except ValueError:
            result["discovery_errors"].append({"sysfs_node": node.name, "error": "invalid HID_ID"})
    result["tobii_camera_present"] = any(x["vid_pid"] == "2104:020f" for x in result["usb"])
    return result


def read_status(nodes, *, seconds=2.0):
    """Open only discovered HID nodes read-only; never probe arbitrary devices."""
    results = []
    opened = {}
    deadline = time.monotonic() + min(max(seconds, 0), 2.0)
    try:
        for item in nodes:
            row = {"node": item["node"], "reports": 0, "status_03d02c": 0,
                   "report_lengths": {}, "headers_first_3_bytes": {}, "errors": []}
            results.append(row)
            try:
                fd = os.open(item["node"], os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
                opened[fd] = (row, Counter(), Counter())
            except OSError as e:
                row["errors"].append({"operation": "open_read_only", "errno": e.errno,
                                      "message": os.strerror(e.errno)})
        total = 0
        while opened and time.monotonic() < deadline and total < 64:
            try:
                ready, _, _ = select.select(list(opened), [], [], max(0, deadline-time.monotonic()))
            except InterruptedError:
                continue
            for fd in ready:
                row, lengths, headers = opened[fd]
                try:
                    data = os.read(fd, 4096)
                    if not data:
                        row["errors"].append({"operation": "read", "error": "end_of_stream"})
                        os.close(fd)
                        del opened[fd]
                        continue
                    total += 1
                    row["reports"] += 1
                    lengths[len(data)] += 1
                    headers[data[:3].hex()] += 1
                    if data.startswith(b"\x03\xd0\x2c"):
                        row["status_03d02c"] += 1
                    row["report_lengths"] = dict(lengths)
                    row["headers_first_3_bytes"] = dict(headers)
                except OSError as e:
                    if e.errno in (errno.EAGAIN, errno.EINTR):
                        continue
                    row["errors"].append({"operation": "read", "errno": e.errno,
                                          "message": os.strerror(e.errno)})
                    os.close(fd)
                    del opened[fd]
                if total >= 64:
                    break
    finally:
        for fd in opened:
            os.close(fd)
    return results


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", required=True, type=Path, help="new JSON output file; never overwritten")
    p.add_argument("--read-hid", action="store_true", help="also read HTC input reports for at most 2 seconds")
    args = p.parse_args(argv)
    if not sys.platform.startswith("linux"):
        p.error("this diagnostic requires Linux sysfs")
    # Reserve output first: do not touch devices if the file cannot be created.
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w") as out:
        result = discover()
        result["mode"] = "read_only_hid" if args.read_hid else "sysfs_only"
        result["writes_or_ioctls_issued"] = False
        if args.read_hid:
            result["hid_reads"] = read_status(result["htc_hid"])
        json.dump(result, out, indent=2)
        out.write("\n")
    print(f"Saved read-only diagnostic to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
