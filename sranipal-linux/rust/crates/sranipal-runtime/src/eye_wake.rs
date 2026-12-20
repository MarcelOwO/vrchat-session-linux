//! The optional HTC status HID associated with a wearable eye generation.
use serde::Serialize;
use sranipal_hid::{
    sys::Kernel,
    worker::{DeviceTransport, Worker},
    Device, Error as HidError, Kind,
};
use sranipal_usb::discovery;
use std::{cell::Cell, collections::BTreeMap, fmt, path::Path, sync::Mutex, time::Duration};

const STOP_TIMEOUT: Duration = Duration::from_secs(1);

#[derive(Debug)]
pub enum WakeError {
    Invalid(&'static str),
    Discovery(discovery::Error),
    Open(HidError),
    Verify(HidError),
    SerialMismatch,
    Worker(HidError),
    Stop(HidError),
    StartupCleanup { start: HidError, stop: HidError },
}

impl WakeError {
    /// Warm USB may proceed after a missing candidate or failure to open it.
    /// An error verifying the fd or starting a worker must remain visible.
    pub fn is_missing_or_open_denied(&self) -> bool {
        self.is_missing()
            || self.is_open_permission()
            || matches!(self, Self::Open(e) if e.kind == Kind::Disconnected)
    }

    pub fn is_missing(&self) -> bool {
        matches!(self, Self::Discovery(discovery::Error::NotFound))
    }

    pub fn is_open_permission(&self) -> bool {
        matches!(self, Self::Open(e) if e.kind == Kind::Permission || matches!(e.errno, libc::EACCES | libc::EPERM))
    }

    pub fn is_disconnected(&self) -> bool {
        matches!(self, Self::Open(e) | Self::Verify(e) | Self::Worker(e)
            if e.kind == Kind::Disconnected)
    }
}

impl fmt::Display for WakeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(s) => f.write_str(s),
            Self::Discovery(e) => write!(f, "HTC status HID discovery: {e:?}"),
            Self::SerialMismatch => {
                f.write_str("HTC status HID serial differs from the bound device")
            }
            Self::StartupCleanup { start, stop } => {
                write!(f,
                "HTC status worker startup failed ({start:?}) and could not be joined ({stop:?})")
            }
            Self::Open(e) => write!(f, "opening HTC status HID: {e:?}"),
            Self::Verify(e) => write!(f, "verifying HTC status HID: {e:?}"),
            Self::Worker(e) => write!(f, "HTC status worker: {e:?}"),
            Self::Stop(e) => write!(f, "stopping HTC status worker: {e:?}"),
        }
    }
}
impl std::error::Error for WakeError {}

#[derive(Debug, Default, Clone, Serialize)]
pub struct WakeStats {
    pub valid_status_reports: u64,
    pub ignored_reports: u64,
    pub status_requests_sent: u64,
    pub keepalive_responses_sent: u64,
    pub status_codes: BTreeMap<u8, u64>,
    pub joined: bool,
}

pub struct Wake<K: Kernel + 'static> {
    pub port: String,
    pub serial: Vec<u8>,
    worker: Worker<DeviceTransport<K>>,
    stop_attempted: Cell<bool>,
}

/// Owns the checked descriptor. Opening and verification issue no feature reports.
pub(crate) struct VerifiedWake<K: Kernel> {
    port: String,
    serial: Vec<u8>,
    device: Device<K>,
}

impl<K: Kernel + 'static> VerifiedWake<K> {
    pub(crate) fn open(
        kernel: K,
        sysfs_root: &Path,
        hub: Option<&str>,
        expected_port: Option<&str>,
        expected_serial: Option<&[u8]>,
    ) -> Result<Self, WakeError> {
        if expected_serial.is_some() && expected_port.is_none() {
            return Err(WakeError::Invalid(
                "a bound HID serial requires its USB port",
            ));
        }
        if expected_port.is_some_and(|p| !discovery::valid_hub(p))
            || hub.is_some_and(|h| {
                !discovery::valid_hub(h)
                    || expected_port
                        .is_some_and(|p| !p.strip_prefix(h).is_some_and(|s| s.starts_with('.')))
            })
        {
            return Err(WakeError::Invalid("invalid or out-of-hub HID port"));
        }
        let mut candidates =
            discovery::discover_hid(sysfs_root, true).map_err(WakeError::Discovery)?;
        let index =
            discovery::select_hid(&candidates, expected_port, hub).map_err(WakeError::Discovery)?;
        let candidate = candidates.swap_remove(index);
        let mut device = Device::open(kernel, &candidate.node, true).map_err(WakeError::Open)?;
        device
            .require_port(&candidate.usb_topology, sysfs_root)
            .map_err(WakeError::Verify)?;
        device.require_status_usage().map_err(WakeError::Verify)?;
        let serial = device.serial().map_err(WakeError::Verify)?;
        if expected_serial.is_some_and(|expected| expected != serial) {
            return Err(WakeError::SerialMismatch);
        }
        Ok(Self {
            device,
            port: candidate.usb_topology,
            serial,
        })
    }

    pub(crate) fn start(self, ready_timeout: Duration) -> Result<Wake<K>, WakeError> {
        if ready_timeout.is_zero() {
            return Err(WakeError::Invalid("HID readiness timeout must be positive"));
        }
        let transport = DeviceTransport {
            device: Mutex::new(Some(self.device)).into(),
        };
        let worker = Worker::new(transport, &self.serial, true, true).map_err(WakeError::Worker)?;
        worker.start().map_err(WakeError::Worker)?;
        if let Err(start) = worker.wait_ready(ready_timeout) {
            if let Err(stop) = worker.stop(STOP_TIMEOUT) {
                return Err(WakeError::StartupCleanup { start, stop });
            }
            return Err(WakeError::Worker(start));
        }
        Ok(Wake {
            port: self.port,
            serial: self.serial,
            worker,
            stop_attempted: Cell::new(false),
        })
    }
}

impl<K: Kernel + 'static> Wake<K> {
    #[cfg(test)]
    fn start(
        kernel: K,
        sysfs_root: &Path,
        hub: Option<&str>,
        expected_port: Option<&str>,
        expected_serial: Option<&[u8]>,
        ready_timeout: Duration,
    ) -> Result<Self, WakeError> {
        VerifiedWake::open(kernel, sysfs_root, hub, expected_port, expected_serial)?
            .start(ready_timeout)
    }
    pub fn check(&self) -> Result<(), WakeError> {
        self.worker.check().map_err(WakeError::Worker)
    }

    pub fn snapshot(&self) -> WakeStats {
        let s = self.worker.snapshot();
        WakeStats {
            valid_status_reports: s.valid,
            ignored_reports: s.ignored,
            status_requests_sent: s.requests,
            keepalive_responses_sent: s.responses,
            status_codes: s
                .codes
                .iter()
                .enumerate()
                .filter(|(_, n)| **n != 0)
                .map(|(code, &count)| (code as u8, count))
                .collect(),
            joined: s.joined,
        }
    }

    /// A successful join may still carry the worker's own I/O or close error.
    pub fn stop(&self) -> Result<(), WakeError> {
        self.stop_attempted.set(true);
        self.worker.stop(STOP_TIMEOUT).map_err(WakeError::Stop)?;
        match self.worker.snapshot().error {
            Some(error) => Err(WakeError::Worker(error)),
            None => Ok(()),
        }
    }
}

impl<K: Kernel + 'static> Drop for Wake<K> {
    fn drop(&mut self) {
        // A timed-out join leaves fd ownership with the worker. Do not extend
        // that deadline or close the descriptor beneath the thread's ioctl.
        if !self.stop_attempted.get() {
            let _ = self.stop();
        }
    }
}

#[cfg(test)]
pub(crate) mod fixture;
#[cfg(test)]
mod tests;
