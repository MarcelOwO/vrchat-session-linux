import contextlib
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from sranipal_linux.dashboard_settings import EyeSettings
from sranipal_linux.eye_diagnostics import EyeDiagnosticsServer, read_status
from sranipal_linux.lip_diagnostics import FacialDiagnosticsServer
from sranipal_linux.runtime_host import _announce_ports
from sranipal_linux.tobii_status import PROTOCOL_UNAUTHORIZED
from sranipal_linux.tracking_health import tracking_health


class TrackingHealthTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        path = self.directory / "eye.ini"
        stack.enter_context(patch.dict("os.environ", {
            "SRANIPAL_LINUX_EYE_ENABLED": "1",
            "SRANIPAL_LINUX_FRAME_DIR": str(self.directory),
            "SRANIPAL_LINUX_USER_CONFIG": str(path),
        }))
        self.settings = EyeSettings(path)
        self.stack = stack

    def eye(self, **fields):
        server = self.stack.enter_context(EyeDiagnosticsServer(directory=self.directory))
        server._publish_snapshot({
            "schema": 1, "module": "eye", "snapshot_monotonic_ns": time.monotonic_ns(), **fields,
        })
        return server

    def face(self, **fields):
        server = self.stack.enter_context(FacialDiagnosticsServer(directory=self.directory))
        server._publish_snapshot({
            "schema": 1, "module": "face", "snapshot_monotonic_ns": time.monotonic_ns(), **fields,
        })
        return server

    def test_expired_sdk_port_record_is_ignored(self):
        with _announce_ports("eye", (49152, 49153)):
            self.assertEqual(tracking_health()["host"]["state"], "listening")
        self.assertTrue((self.directory / "eye.ports").exists())
        self.assertEqual(tracking_health()["host"]["state"], "waiting")

    def test_mouth_tracks_independently_when_eyes_are_disabled(self):
        self.face(runtime_state="running", frames_published=25, last_frame_monotonic_ns=time.monotonic_ns())
        health = tracking_health()
        self.assertEqual(health["eye"]["state"], "disabled")
        self.assertEqual(health["face"]["state"], "tracking")
        self.assertEqual(health["host"]["state"], "waiting")

    def test_stalled_frame_stays_stale_with_an_alive_producer_and_current_diagnostics(self):
        self.settings.update(accepted=1, enabled=1)
        self.eye(service_state="streaming", last_publication={
            "publication_complete_monotonic_ns": time.monotonic_ns() - 2_000_000_000,
        })
        self.face(runtime_state="reconnecting")
        health = tracking_health(self.directory)
        self.assertEqual(health["eye"]["state"], "stale")
        self.assertGreaterEqual(health["eye"]["age_ms"], 2000)
        self.assertEqual(health["face"]["state"], "recovering")

    def test_denied_eyelid_images_still_report_wearable_gaze(self):
        self.settings.update(accepted=1, enabled=1)
        self.eye(
            service_state="streaming", limited_image_subscription_error=PROTOCOL_UNAUTHORIZED,
            last_publication={"publication_complete_monotonic_ns": time.monotonic_ns()},
            usb_device_info={"private_serial": "must not appear"},
        )
        health = tracking_health()
        self.assertEqual(health["eye"]["state"], "tracking")
        self.assertEqual(health["eye"]["mode"], "wearable")
        self.assertEqual(health["face"]["state"], "waiting")
        self.assertNotIn("must not appear", str(health))

    def test_host_can_report_fresh_mouth_frames_without_face_diagnostics(self):
        self.eye(service_state="starting", facial_input={
            "connected": True, "delivered": 3, "last_published_ns": time.monotonic_ns(),
        })
        health = tracking_health()
        self.assertEqual(health["eye"]["state"], "disabled")
        self.assertEqual(health["face"]["state"], "tracking")
        self.assertIn("SDK host", health["face"]["detail"])

    def test_diagnostics_deadline_applies_across_fragmented_reads(self):
        stop = threading.Event()
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.directory / "eye-diagnostics.sock"))
            server.listen()

            def drip_feed():
                with server.accept()[0] as peer:
                    peer.recv(8)
                    for byte in b"\x0f\x00\x00\x00" + b'{"schema": 1}  ':
                        if stop.wait(.025):
                            break
                        try:
                            peer.sendall(bytes((byte,)))
                        except OSError:
                            break

            worker = threading.Thread(target=drip_feed, daemon=True)
            worker.start()
            try:
                with self.assertRaises(TimeoutError):
                    read_status(directory=self.directory, timeout=.125)
            finally:
                stop.set()
                worker.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
