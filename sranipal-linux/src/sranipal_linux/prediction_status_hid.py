"""Deliver the predictor's SetEyeStatus report on the HTC HID selected at wake."""
import hmac

from .eye_hid import build_tracking_status
from .hid_control import LinuxHid

_STATUS_REPORTS = (build_tracking_status(0), build_tracking_status(1))


class PredictionStatusHid:
    def __init__(self, node, port, serial):
        self.node = node
        self.port = port
        self._serial = serial
        self.attempts = 0
        self.selection_failures = 0
        self.reports_sent = 0
        self.transfer_errors = 0
        self.close_errors = 0
        self.last_outcome = None

    def __call__(self, report):
        if not isinstance(report, bytes) or report not in _STATUS_REPORTS:
            raise ValueError('Expected an HTC predictor status report')
        self.attempts += 1
        # A separate handle mirrors the DLL's per-call lifetime. It can never
        # close the background keepalive reader or write to a reused hidraw node.
        try:
            hid = LinuxHid(self.node, writable=True)
        except (OSError, ValueError):
            self.selection_failures += 1
            self.last_outcome = 'hid_unavailable'
            return 1
        try:
            try:
                if self.port is not None:
                    hid.require_usb_port(self.port)
                hid.require_tracking_status_report()
                if not hmac.compare_digest(hid.serial_bytes(), self._serial):
                    raise ValueError('HTC status device serial changed')
            except (OSError, ValueError):
                self.selection_failures += 1
                self.last_outcome = 'hid_unavailable'
                return 1
            try:
                hid.send_feature(report)
            except OSError:
                self.transfer_errors += 1
                self.last_outcome = 'transfer_unconfirmed'
            else:
                self.reports_sent += 1
                self.last_outcome = 'sent'
            # The Windows sender discards the result of HidD_SetFeature.
            return 0
        finally:
            try:
                hid.close()
            except OSError:
                self.close_errors += 1

    def snapshot(self):
        return dict(attempts=self.attempts, reports_sent=self.reports_sent,
                    selection_failures=self.selection_failures, transfer_errors=self.transfer_errors,
                    close_errors=self.close_errors, last_outcome=self.last_outcome)
