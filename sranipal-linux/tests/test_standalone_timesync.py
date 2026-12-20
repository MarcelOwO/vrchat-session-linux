"""Drive the eye producer's clock sampler through the standalone host and compiled SDK."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import ctypes
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import unittest

from sranipal_linux.eye_service import EyeService
from test_eye_service import FakeSession, Pipeline
from test_standalone_sdk_clients import (
    DEFAULT_HOST, ROOT, SDK, ask, publish_pair, receive, standalone_host, stop_client,
)


def sdk_peer():
    sdk = ctypes.CDLL(str(SDK))
    sdk.Initial.argtypes = [ctypes.c_int32, ctypes.c_void_p]
    sdk.Release.argtypes = [ctypes.c_int32]
    sdk.SRanipal_UpdateTimeSync.argtypes = []
    sdk.SRanipal_UpdateTimeSync.restype = ctypes.c_int32
    sdk.SRanipal_GetSystemTime.argtypes = [ctypes.POINTER(ctypes.c_int64)]
    print(json.dumps("ready"), flush=True)
    for line in sys.stdin:
        action = line.strip()
        if action == "connect":
            status = sdk.CreateRuntimeConnection()
        elif action == "initialize":
            status = sdk.Initial(2, None)
        elif action == "sync":
            status = sdk.SRanipal_UpdateTimeSync()
        elif action == "clock":
            value = ctypes.c_int64(-99)
            code = sdk.SRanipal_GetSystemTime(ctypes.byref(value))
            status = [code, value.value]
        elif action == "release":
            status = sdk.Release(2)
        elif action == "disconnect":
            status = sdk.SRanipalLinux_DestroyRuntimeConnection()
        else:
            raise ValueError(action)
        print(json.dumps(status), flush=True)


@unittest.skipUnless(SDK.is_file() and DEFAULT_HOST.is_file(), "Build the Linux SDK and standalone Rust host")
class StandaloneTimeSyncTests(unittest.TestCase):
    def test_remote_update_uses_the_live_sampler_and_preserves_status(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            frames, reader = root / "producer", root / "client"
            stack.enter_context(standalone_host(frames))
            reader.mkdir(mode=0o700)
            os.link(frames / "eye.ports", reader / "eye.ports")
            env = {k: v for k, v in os.environ.items() if not k.startswith("SRANIPAL_")}
            env.update(SRANIPAL_LINUX_FRAME_DIR=str(reader), SRANIPAL_LINUX_HID_NODE="frame",
                       XDG_RUNTIME_DIR=temp, HOME=temp)
            peer = subprocess.Popen([sys.executable, __file__, "--sdk-peer"], env=env,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            stack.callback(stop_client, peer)
            self.assertEqual(receive(peer), "ready")
            statuses = {"before_initial": ask(peer, "sync")}
            publish_pair(frames, 0, .5)
            self.assertEqual(ask(peer, "connect"), 0)
            report = self.clock_requests(peer, frames, stack)
            statuses.update(report["statuses"])
            self.assertEqual(ask(peer, "disconnect"), 0)
            statuses["after_disconnect"] = ask(peer, "sync")
            self.assertEqual(sorted(p.name for p in reader.iterdir()), ["eye.ports"])
            self.assertEqual(statuses["before_initial"], -2)
            self.assertEqual(statuses["after_disconnect"], -2)
            self.report = {**report, "statuses": statuses, "ports_only_client": True,
                           "sdk_sha256": hashlib.sha256(SDK.read_bytes()).hexdigest()}

    def clock_requests(self, peer, frames, stack):
        statuses = {}
        publish_pair(frames, 1, .5)
        statuses["before_eye_initial"] = ask(peer, "sync")
        self.assertEqual(ask(peer, "clock"), [1011, 0])
        self.assertEqual(ask(peer, "initialize"), 0)
        self.check_host_clock(peer)
        statuses["frame_only"] = ask(peer, "sync")

        session = FakeSession()
        service = EyeService(session, clock_method="ctrl1", sync_interval=100,
                             pipeline=Pipeline(), publisher=lambda _: None,
                             clock=lambda: 0., clock_ns=lambda: 0)
        stack.callback(service.close)
        server = service.enable_timesync_api(directory=frames, attempt_limit=3)
        service.start()
        service.step(10)  # Complete initial scheduled sampling before the SDK requests.
        with ThreadPoolExecutor(1) as caller:
            attempts = {}
            for name, outcomes in (("retried_success", (False, True)), ("exhausted", (False, False, False))):
                pending = caller.submit(ask, peer, "sync")
                self.assertTrue(server.requested.wait(1), "SDK request did not reach the producer")
                start = len(session.calls)
                for accepted in outcomes:
                    session.accept = accepted
                    service.step(10)
                statuses[name] = pending.result(timeout=2)
                expected = ["sync-ctrl1", "poll"] * len(outcomes)
                self.assertEqual(session.calls[start:], expected)
                attempts[name] = len(outcomes)

            # Occupy the shared sampler with another caller. The remote SDK must
            # receive BUSY without consuming or completing that caller's request.
            owner = caller.submit(service.timesync_requests.request_status)
            self.assertTrue(server.requested.wait(1))
            statuses["busy"] = ask(peer, "sync")
            self.assertFalse(owner.done())
            session.accept = True
            service.step(10)
            self.assertEqual(owner.result(timeout=2), 0)

        statuses["timeout"] = ask(peer, "sync")
        self.assertFalse(server.requested.is_set())
        previous = session.calls.count("sync-ctrl1")
        service.step(10)
        self.assertEqual(session.calls.count("sync-ctrl1"), previous)
        service.close()
        publish_pair(frames, 2, .5)
        statuses["producer_closed"] = ask(peer, "sync")
        self.assertEqual(ask(peer, "release"), 0)
        statuses["after_eye_release"] = ask(peer, "sync")
        self.check_host_clock(peer)
        self.assertEqual(statuses, {"before_eye_initial": 1011, "after_eye_release": 1023,
                                    "frame_only": 1023, "retried_success": 0, "exhausted": -1,
                                    "busy": 13, "timeout": 13, "producer_closed": 1023})
        return {"statuses": statuses, "clock_attempts": attempts,
                "host_sha256": hashlib.sha256(DEFAULT_HOST.read_bytes()).hexdigest()}

    def check_host_clock(self, peer):
        begin = time.monotonic_ns() // 1000
        code, micros = ask(peer, "clock")
        end = time.monotonic_ns() // 1000
        self.assertEqual(code, 0)
        self.assertTrue(0 <= micros < 1 << 40)
        self.assertLessEqual((micros - begin) % (1 << 40), end - begin)


def windows_report(sdk_directory):
    from unittest.mock import patch
    with patch.object(sys, "path", [str(ROOT / "tools"), *sys.path]):
        from verify_windows_runtime_peer import build_probe

    trial = StandaloneTimeSyncTests()
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        root = Path(temp)
        hashes, env = build_probe(sdk_directory, root)

        def shutdown_wine():
            subprocess.run(["wineserver", "-k"], env=env, check=False, timeout=15)
            subprocess.run(["wineserver", "-w"], env=env, check=True, timeout=15)

        stack.callback(shutdown_wine)
        frames = root / "producer"
        _, ports = stack.enter_context(standalone_host(frames, master_port=8100, alive_port=8101))
        publish_pair(frames, 0, .5)
        client = subprocess.Popen([root / "sr_runtime.exe", *map(str, ports), "--clock-sampler"],
                                  cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        stack.callback(stop_client, client)
        deadline = time.monotonic() + 60
        while not select.select([client.stdout], [], [], .15)[0]:
            if time.monotonic() > deadline:
                raise TimeoutError("Original Windows SDK did not reach the clock probe")
            publish_pair(frames, 0, .5)
        trial.assertEqual(receive(client), "ready")
        report = trial.clock_requests(client, frames, stack)
        client.stdin.close()
        client.stdin = None
        trial.assertEqual(client.wait(timeout=5), 0)
        return {**report, "sdk_sha256": hashes["SRanipal"], "client_sha256": hashes["ViveSR_Client"]}


if __name__ == "__main__":
    if sys.argv[1:] == ["--sdk-peer"]:
        sdk_peer()
    elif sys.argv[1:2] == ["--windows-report"] and len(sys.argv) > 2:
        print(json.dumps([windows_report(Path(sdk)) for sdk in sys.argv[2:]], indent=2))
    elif sys.argv[1:] == ["--report"]:
        trial = StandaloneTimeSyncTests("test_remote_update_uses_the_live_sampler_and_preserves_status")
        trial.test_remote_update_uses_the_live_sampler_and_preserves_status()
        print(json.dumps(trial.report, indent=2))
    else:
        unittest.main()
