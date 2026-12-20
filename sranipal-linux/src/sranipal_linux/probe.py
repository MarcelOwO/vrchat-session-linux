"""Read-only USB/sysfs probe. Does not initialize cameras or change firmware."""
import argparse
import json
import os
from pathlib import Path

KNOWN = {"0bb4:0309": "VIVE control HID (ReVision reference)",
         "2104:020f": "Tobii eye device (ReVision reference)",
         "0bb4:0321": "VIVE Facial Tracker"}

def text(path):
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return None

def tracking_usb_devices(root=Path("/sys")):
    """Report enumeration even before HID and video device nodes appear."""
    devices = []
    for path in sorted((root / "bus/usb/devices").glob("*")):
        vendor, product = text(path / "idVendor"), text(path / "idProduct")
        if not vendor or not product:
            continue
        identity = vendor.lower() + ":" + product.lower()
        # Do not collect unrelated serial numbers or unrelated USB devices.
        if vendor.lower() not in {"0bb4", "2104"}:
            continue
        interfaces = []
        for interface in sorted(path.glob(path.name + ":*")):
            try:
                driver = (interface / "driver").readlink().name
            except OSError:
                driver = None
            interfaces.append({"interface":interface.name, "class":text(interface/"bInterfaceClass"),
                               "driver":driver})
        devices.append({"path": path.name, "id": identity,
                        "authorized":text(path/"authorized"), "interfaces":interfaces,
                        "product": text(path / "product"), "role": KNOWN.get(identity, "HTC/Tobii device; role unverified")})
    return devices


def probe(root=Path("/sys")):
    devices = tracking_usb_devices(root)
    nodes = []
    for family in ("hidraw", "video4linux"):
        for path in sorted((root / "class" / family).glob("*")):
            node = Path("/dev") / path.name
            nodes.append({"path": str(node), "readable": os.access(node, os.R_OK),
                          "writable": os.access(node, os.W_OK), "sysfs": str(path.resolve()),
                          "name": text(path / "name")})
    return {"usb": devices, "nodes": nodes,
            "eye_usb_visible": any(d["id"] == "2104:020f" for d in devices),
            "note": "IDs are reference candidates; absence is not proof of missing hardware. No device commands were sent."}

def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    print(json.dumps(probe(), indent=2))

if __name__ == "__main__":
    main()
