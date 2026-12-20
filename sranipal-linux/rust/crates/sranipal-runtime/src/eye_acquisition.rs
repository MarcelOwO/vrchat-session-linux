//! Open an enumerated eye tracker on its verified physical port and start
//! the ordinary wearable subscription. Each invocation owns one connection.
use crate::{
    eye_link::RequestError,
    eye_startup::{CalibrationPolicy, StartupConfig, StartupError, WearableStartup},
};
use sranipal_core::{
    usb,
    wire::{broker::Broker, Framer, Mode},
};
use sranipal_usb::{
    discovery::{self, UsbCandidate},
    sys::Kernel,
    ClockMethod, Device, Kind, Profile,
};
use std::{fmt, path::PathBuf, time::Duration};

#[derive(Clone)]
pub struct AcquisitionConfig {
    pub sysfs_root: PathBuf,
    pub sysfs_name: Option<String>,
    pub hub: Option<String>,
    pub io_timeout: Duration,
    pub startup: StartupConfig,
    pub calibration: CalibrationPolicy,
    pub frequency_dir: Option<PathBuf>,
}

pub struct AcquiredEye<K: Kernel> {
    pub candidate: UsbCandidate,
    pub device_info: Vec<(String, String)>,
    pub clock_method: ClockMethod,
    pub channel: u32,
    pub startup: WearableStartup<Device<K>>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Stage {
    Config,
    Discovery,
    Open,
    DeviceInfo,
    ClockProbe,
    Channel,
    Close,
    Startup,
}

#[derive(Debug)]
pub enum Cause {
    Invalid(&'static str),
    Stopped,
    Deadline,
    Clock(crate::Error),
    Discovery(discovery::Error),
    Usb(sranipal_usb::Error),
    DeviceInfo(usb::Error),
    Startup(Box<StartupError>),
}

#[derive(Debug)]
pub struct AcquisitionError {
    pub stage: Stage,
    pub cause: Cause,
    /// A subsequent discovery can remain bound to the same physical port even
    /// if usbfs node numbering changes between selection and interface claim.
    pub selected_topology: Option<String>,
}

impl AcquisitionError {
    fn new(stage: Stage, cause: Cause) -> Self {
        Self {
            stage,
            cause,
            selected_topology: None,
        }
    }
    fn usb_error(&self) -> Option<&sranipal_usb::Error> {
        match &self.cause {
            Cause::Usb(error) => Some(error),
            Cause::Startup(error) => match error.as_ref() {
                StartupError::Usb(e) | StartupError::Request(RequestError::Usb(e)) => Some(e),
                _ => None,
            },
            _ => None,
        }
    }
    pub fn is_disconnected(&self) -> bool {
        self.usb_error()
            .is_some_and(|e| e.kind == Kind::Disconnected)
    }
    pub fn is_deadline(&self) -> bool {
        matches!(self.cause, Cause::Deadline)
            || matches!(&self.cause, Cause::Startup(e) if matches!(e.as_ref(), StartupError::Deadline))
    }
    pub fn may_end_at_duration(&self) -> bool {
        // A submitted open or close can take effect before usbfs times out.
        self.usb_error().is_some_and(|e| {
            e.kind == Kind::Deadline
                || (e.errno == libc::ETIMEDOUT
                    && matches!(
                        self.stage,
                        Stage::DeviceInfo | Stage::ClockProbe | Stage::Startup
                    ))
        })
    }
}

impl fmt::Display for AcquisitionError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "eye acquisition {:?}", self.stage)?;
        if let Some(ref port) = self.selected_topology {
            write!(f, " on {port}")?;
        }
        match &self.cause {
            Cause::Invalid(message) => write!(f, ": {message}"),
            Cause::Stopped => f.write_str(": stop requested"),
            Cause::Deadline => f.write_str(": overall startup deadline expired"),
            Cause::Clock(error) => write!(f, ": {error}"),
            Cause::Discovery(error) => write!(f, ": {error:?}"),
            Cause::Usb(error) => write!(f, ": USB {:?} (errno {})", error.kind, error.errno),
            Cause::DeviceInfo(error) => write!(f, ": invalid device information ({error:?})"),
            Cause::Startup(error) => write!(f, ": {error}"),
        }
    }
}
impl std::error::Error for AcquisitionError {}

struct Timing<'a, C> {
    clock: &'a mut C,
    stop: &'a mut dyn FnMut() -> bool,
    overall_ns: u64,
    timeout_ns: u64,
}
impl<C: FnMut() -> crate::Result<u64>> Timing<'_, C> {
    fn now(&mut self, stage: Stage) -> Result<u64, AcquisitionError> {
        if (self.stop)() {
            return Err(AcquisitionError::new(stage, Cause::Stopped));
        }
        let now = (self.clock)().map_err(|e| AcquisitionError::new(stage, Cause::Clock(e)))?;
        if now >= self.overall_ns {
            return Err(AcquisitionError::new(stage, Cause::Deadline));
        }
        Ok(now)
    }
    fn io_deadline(&mut self, stage: Stage) -> Result<f64, AcquisitionError> {
        let now = self.now(stage)?;
        let end = now.saturating_add(self.timeout_ns).min(self.overall_ns);
        Ok(end as f64 / 1_000_000_000.)
    }
}

impl AcquisitionConfig {
    pub(crate) fn validate(&self, now_ns: u64) -> Result<(), AcquisitionError> {
        if self.io_timeout.is_zero() {
            return Err(AcquisitionError::new(
                Stage::Config,
                Cause::Invalid("I/O timeout must be positive"),
            ));
        }
        if let Some(hub) = &self.hub {
            if !discovery::valid_hub(hub) {
                return Err(AcquisitionError::new(
                    Stage::Config,
                    Cause::Discovery(discovery::Error::InvalidTopology),
                ));
            }
            if self.sysfs_name.as_deref().is_some_and(|port| {
                !port
                    .strip_prefix(hub)
                    .is_some_and(|suffix| suffix.starts_with('.'))
            }) {
                return Err(AcquisitionError::new(
                    Stage::Config,
                    Cause::Invalid("selected eye tracker topology is outside the headset hub"),
                ));
            }
        }
        self.startup
            .prepare_subscription(now_ns)
            .map(|_| ())
            .map_err(|e| AcquisitionError::new(Stage::Config, Cause::Startup(Box::new(e))))
    }
}

/// Perform one selection and open attempt. Re-enumeration and optional HID
/// wake belong to the supervisor. The supplied clock uses CLOCK_MONOTONIC
/// nanoseconds; the usbfs kernel must use the same clock domain.
pub fn acquire<K: Kernel>(
    kernel: K,
    config: AcquisitionConfig,
    clock_ns: &mut impl FnMut() -> crate::Result<u64>,
    stop: &mut impl FnMut() -> bool,
) -> Result<AcquiredEye<K>, AcquisitionError> {
    let mut time = Timing {
        clock: clock_ns,
        stop,
        overall_ns: config.startup.deadline_ns,
        timeout_ns: u64::try_from(config.io_timeout.as_nanos()).unwrap_or(u64::MAX),
    };
    config.validate(time.now(Stage::Config)?)?;

    let discovery_error = |e| AcquisitionError::new(Stage::Discovery, Cause::Discovery(e));
    let mut devices = discovery::discover_usb(&config.sysfs_root).map_err(discovery_error)?;
    let selected = discovery::select_usb(
        &devices,
        config.sysfs_name.as_deref(),
        config.hub.as_deref(),
    )
    .map_err(discovery_error)?;
    let candidate = devices.swap_remove(selected);
    let result = acquire_selected(kernel, config, &candidate, &mut time);
    result.map_err(|mut error| {
        error.selected_topology = Some(candidate.topology);
        error
    })
}

fn acquire_selected<K: Kernel, C: FnMut() -> crate::Result<u64>>(
    kernel: K,
    config: AcquisitionConfig,
    candidate: &UsbCandidate,
    time: &mut Timing<'_, C>,
) -> Result<AcquiredEye<K>, AcquisitionError> {
    let usb_failure = |stage| move |error| AcquisitionError::new(stage, Cause::Usb(error));
    time.now(Stage::Open)?;
    let mut device = Device::open(
        kernel,
        &candidate.device_node,
        Profile::Platform,
        Some(&candidate.topology),
    )
    .map_err(usb_failure(Stage::Open))?;

    let raw = device
        .query_info(time.io_deadline(Stage::DeviceInfo)?)
        .map_err(usb_failure(Stage::DeviceInfo))?;
    let device_info = usb::device_info(&raw, Profile::Platform)
        .map_err(|e| AcquisitionError::new(Stage::DeviceInfo, Cause::DeviceInfo(e)))?;
    let method = device
        .probe_clock(time.io_deadline(Stage::ClockProbe)?)
        .map_err(usb_failure(Stage::ClockProbe))?;
    let clock_method = match method {
        3 => ClockMethod::Ctrl1,
        2 => ClockMethod::Legacy,
        _ => {
            return Err(AcquisitionError::new(
                Stage::ClockProbe,
                Cause::Invalid("unknown clock method"),
            ))
        }
    };
    let channel = device
        .next_unused_channel()
        .map_err(usb_failure(Stage::Channel))?;
    let framer = Framer::new(Mode::Platform(channel)).map_err(|e| {
        AcquisitionError::new(
            Stage::Channel,
            Cause::Startup(Box::new(StartupError::Framing(e))),
        )
    })?;
    device
        .channel(channel, true, time.io_deadline(Stage::Channel)?)
        .map_err(usb_failure(Stage::Channel))?;
    let now = match time.now(Stage::Startup) {
        Ok(now) => now,
        Err(error) => {
            // The channel is confirmed open. Give its close transfer an I/O
            // interval of its own even if the requested run has just ended.
            let now =
                (time.clock)().map_err(|e| AcquisitionError::new(Stage::Close, Cause::Clock(e)))?;
            let end = now.saturating_add(time.timeout_ns) as f64 / 1_000_000_000.;
            device
                .channel(channel, false, end)
                .map_err(usb_failure(Stage::Close))?;
            return Err(error);
        }
    };
    let broker = Broker::new(64).expect("default platform request broker capacity");
    let startup = WearableStartup::start_with_settings(
        device,
        broker,
        framer,
        config.startup,
        now,
        config.calibration,
        config.frequency_dir,
    )
    .map_err(|e| AcquisitionError::new(Stage::Startup, Cause::Startup(Box::new(e))))?;
    Ok(AcquiredEye {
        candidate: candidate.clone(),
        device_info,
        clock_method,
        channel,
        startup,
    })
}

#[cfg(test)]
mod tests;
