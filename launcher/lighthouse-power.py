#!/usr/bin/python3
"""Set managed V2 base stations to a verified power state using BlueZ."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
import re
import signal
import sys
from threading import Event
from time import monotonic

import dbus
from dbus.mainloop.glib import threads_init


ADAPTER = "org.bluez.Adapter1"
DEVICE = "org.bluez.Device1"
SERVICE = "org.bluez.GattService1"
CHAR = "org.bluez.GattCharacteristic1"
POWER_SERVICE = "00001523-1212-efde-1523-785feabcd124"
POWER_CHAR = "00001525-1212-efde-1523-785feabcd124"
# V2 write commands differ from the fully-awake readback. 01/08/09 can be
# reported during startup. See jeroen1602/lighthouse_pm's LighthouseV2Device.
COMMAND = {"on": 0x01, "off": 0x00}
CONFIRMED = {"on": 0x0B, "off": 0x00}


def interface(bus, path, name):
    return dbus.Interface(bus.get_object("org.bluez", path, introspect=False), name)


def objects(bus):
    return interface(bus, "/", "org.freedesktop.DBus.ObjectManager").GetManagedObjects(timeout=4)


def release(method):
    with suppress(dbus.DBusException):
        method(timeout=3)


def discover(bus, addresses, stop, retry):
    inventory = objects(bus)
    adapters = {path for path, obj in inventory.items() if obj.get(ADAPTER, {}).get("Powered")}
    if not adapters:
        raise RuntimeError("no powered Bluetooth adapter")
    with ExitStack() as scanning:
        for path in sorted(adapters):
            adapter = interface(bus, path, ADAPTER)
            try:
                adapter.StartDiscovery(timeout=4)
            except dbus.DBusException as error:
                print(f"{path}: discovery: {error}", file=sys.stderr)
            else:
                scanning.callback(release, adapter.StopDiscovery)
        start = monotonic()
        # BlueZ can retain a station on its old adapter. Give another powered
        # adapter time to see it when its previous connection failed.
        earliest = start + (3 if retry and len(adapters) > 1 else 0)
        while True:
            found = {addr: [] for addr in addresses}
            for path, obj in objects(bus).items():
                device = obj.get(DEVICE, {})
                addr = str(device.get("Address", "")).upper()
                if addr in found and device.get("Adapter") in adapters:
                    found[addr].append((bool(device.get("Connected")), int(device.get("RSSI", -128)), path))
            now = monotonic()
            if (all(found.values()) and now >= earliest) or now - start >= 10 or stop.wait(0.4):
                return {addr: [path for _, _, path in sorted(items, reverse=True)]
                        for addr, items in found.items()}


def power_characteristic(bus, device_path, stop, deadline):
    deadline = min(deadline, monotonic() + 6)
    while not stop.is_set():
        inventory = objects(bus)
        services = {path for path, obj in inventory.items()
                    if obj.get(SERVICE, {}).get("Device") == device_path
                    and obj[SERVICE].get("UUID") == POWER_SERVICE}
        for path, obj in inventory.items():
            char = obj.get(CHAR, {})
            if char.get("Service") in services and char.get("UUID") == POWER_CHAR:
                return interface(bus, path, CHAR), char.get("Flags", ())
        if monotonic() >= deadline:
            break
        stop.wait(0.3)
    raise RuntimeError("V2 power characteristic unavailable")


def set_power(bus, path, mode, stop, deadline):
    device = interface(bus, path, DEVICE)
    props = interface(bus, path, "org.freedesktop.DBus.Properties")
    with ExitStack() as connection:
        if not props.Get(DEVICE, "Connected", timeout=4):
            try:
                device.Connect(timeout=8)
            except dbus.DBusException as error:
                if error.get_dbus_name() == "org.freedesktop.DBus.Error.NoReply":
                    release(device.Disconnect)  # Cancel our still-pending connection.
                if error.get_dbus_name() != "org.bluez.Error.AlreadyConnected":
                    raise
            else:
                connection.callback(release, device.Disconnect)
        char, flags = power_characteristic(bus, path, stop, deadline)
        options = dbus.Dictionary({}, signature="sv")
        desired = bytes([CONFIRMED[mode]])
        if "read" in flags:
            with suppress(dbus.DBusException):
                if bytes(char.ReadValue(options, timeout=4)) == desired:
                    return
        if stop.is_set():
            raise RuntimeError("interrupted")
        if "write" in flags:
            write_type = "request"
        elif "write-without-response" in flags:
            write_type = "command"
        else:
            raise RuntimeError("power characteristic is not writable")
        char.WriteValue(dbus.ByteArray([COMMAND[mode]]),
                        dbus.Dictionary({"type": write_type}, signature="sv"), timeout=5)
        if "read" not in flags:
            raise RuntimeError("power command sent; firmware has no power readback")
        deadline = min(deadline, monotonic() + 20)
        while not stop.is_set():
            value = bytes(char.ReadValue(options, timeout=4))
            if value == desired:
                return
            if monotonic() >= deadline:
                raise RuntimeError(f"last power readback {value.hex() or '(empty)'}, expected {desired.hex()}")
            stop.wait(0.5)
        raise RuntimeError("interrupted")


def station(address, paths, mode, stop):
    if not paths:
        return "unavailable during discovery"
    bus = dbus.SystemBus(private=True)
    try:
        problems = []
        deadline = monotonic() + 36
        for path in paths:
            if stop.is_set():
                return "interrupted"
            if monotonic() >= deadline:
                break
            try:
                set_power(bus, path, mode, stop, deadline)
            except (RuntimeError, dbus.DBusException) as error:
                problems.append(f"{path}: {error}")
            else:
                print(f"{address}: confirmed {'awake' if mode == 'on' else 'asleep'}", flush=True)
                return None
        return "; ".join(problems) or "timed out"
    finally:
        bus.close()


def run(mode, addresses, stop):
    pending = list(addresses)
    with ThreadPoolExecutor() as workers:
        for attempt in (1, 2):
            if stop.is_set():
                break
            try:
                with ExitStack() as connection:
                    bus = dbus.SystemBus(private=True)
                    connection.callback(bus.close)
                    found = discover(bus, pending, stop, retry=attempt > 1)
            except (RuntimeError, dbus.DBusException) as error:
                print(f"Discovery (attempt {attempt}/2): {error}", file=sys.stderr)
                if attempt == 1:
                    stop.wait(1)
                continue
            jobs = {address: workers.submit(station, address, found.get(address, []), mode, stop)
                    for address in pending}
            pending = []
            for address, job in jobs.items():
                try:
                    problem = job.result()
                except dbus.DBusException as error:
                    problem = str(error)
                if problem:
                    print(f"{address} (attempt {attempt}/2): {problem}", file=sys.stderr)
                    pending.append(address)
            if not pending:
                return True
            if attempt == 1:
                stop.wait(1)
    state = "awake" if mode == "on" else "asleep"
    print(f"Confirmed {state}: {len(addresses) - len(pending)}/{len(addresses)}. "
          f"Unconfirmed: {', '.join(pending)}", file=sys.stderr)
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=COMMAND)
    parser.add_argument("addresses", nargs="+", metavar="MAC", type=str.upper)
    args = parser.parse_args()
    if (len(set(args.addresses)) != len(args.addresses) or
            not all(re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", a) for a in args.addresses)):
        parser.error("expected distinct Bluetooth MAC addresses")
    stop = Event()
    threads_init()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, lambda *_: stop.set())
    try:
        return 0 if run(args.mode, args.addresses, stop) and not stop.is_set() else 1
    except (RuntimeError, dbus.DBusException) as error:
        print(f"Lighthouse power check failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
