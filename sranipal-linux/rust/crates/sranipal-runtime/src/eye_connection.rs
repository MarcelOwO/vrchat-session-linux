//! Wait for one paired HTC control interface and Tobii USB generation.
use crate::{
    eye_device::{run_reserved_generation, GenerationConfig, GenerationReport},
    eye_wake::{VerifiedWake, Wake, WakeError},
    publication::EyePublisher,
    Result,
};
use sranipal_core::eye_reconnect::Identity;
use std::{fmt::Display, time::Duration};

#[derive(Debug, Clone, Copy, Default)]
pub struct ConnectionOptions {
    pub device_wait: Option<Duration>,
    pub wake_on_discovery: bool,
}

pub(crate) trait Platform {
    type Hid: sranipal_hid::sys::Kernel + 'static;
    type Usb: sranipal_usb::sys::Kernel;
    fn hid(&mut self) -> Self::Hid;
    fn usb(&mut self) -> Self::Usb;
    fn sleep(&mut self, duration: Duration);
}
struct Linux;
impl Platform for Linux {
    type Hid = sranipal_hid::sys::System;
    type Usb = sranipal_usb::sys::System;
    fn hid(&mut self) -> Self::Hid {
        sranipal_hid::sys::System
    }
    fn usb(&mut self) -> Self::Usb {
        sranipal_usb::sys::System
    }
    fn sleep(&mut self, duration: Duration) {
        std::thread::sleep(duration);
    }
}

fn failure(stage: &'static str, error: impl Display) -> GenerationReport {
    GenerationReport {
        stage,
        outcome: "error",
        error: Some(error.to_string()),
        ..Default::default()
    }
}

fn hid_failure(stage: &'static str, error: &WakeError) -> GenerationReport {
    let mut report = failure(stage, error);
    if error.is_disconnected() {
        report.outcome = "disconnected";
    } else if error.is_missing() {
        report.outcome = "missing";
    }
    report
}

impl ConnectionOptions {
    pub fn run(
        &self,
        config: GenerationConfig,
        bound: Option<&Identity>,
        output: EyePublisher,
        now: &mut impl FnMut() -> Result<u64>,
        stop: &mut impl FnMut() -> bool,
    ) -> GenerationReport {
        self.run_with(&mut Linux, config, bound, output, now, stop)
    }

    pub(crate) fn run_with<P: Platform>(
        &self,
        platform: &mut P,
        mut config: GenerationConfig,
        bound: Option<&Identity>,
        output: EyePublisher,
        now: &mut impl FnMut() -> Result<u64>,
        stop: &mut impl FnMut() -> bool,
    ) -> GenerationReport {
        let started = match now() {
            Ok(t) => t,
            Err(e) => return failure("discovery", e),
        };
        // A warm first connection can have no local HTC HID. Keep that
        // decision across reconnects even if an unrelated HID appears later.
        let bound_port = bound.and_then(|id| id.hid_port.as_deref());
        let bound_serial = bound.and_then(|id| id.hid_serial.as_deref());
        if bound_port.is_some() != bound_serial.is_some() {
            return failure(
                "discovery",
                "bound HTC status interface has an incomplete identity",
            );
        }
        let use_wake = if bound.is_some() {
            bound_port.is_some()
        } else {
            self.wake_on_discovery
        };
        if let Some(id) = bound {
            config.acquisition.sysfs_name = Some(id.usb_port.clone());
            config.acquisition.startup.expected_serial = Some(id.unit_serial.clone());
        }
        let wait = match self.device_wait {
            Some(d) if !d.is_zero() => d,
            None if !use_wake => {
                return run_reserved_generation(config, platform.usb(), output, now, stop)
            }
            _ => {
                return failure(
                    "discovery",
                    "wake and device wait require a positive discovery interval",
                )
            }
        };
        if let Err(error) = config.acquisition.validate(started) {
            return failure("acquisition", error);
        }
        let startup_budget = config.acquisition.startup.deadline_ns - started;
        let Some(end) = u64::try_from(wait.as_nanos())
            .ok()
            .and_then(|d| started.checked_add(d))
        else {
            return failure("discovery", "device wait exceeds monotonic clock range");
        };
        let end = end.min(config.deadline_ns.unwrap_or(u64::MAX));
        let mut verified: Option<VerifiedWake<P::Hid>> = None;
        let mut worker = None;
        let mut last = None;
        let mut result = loop {
            let tick = match now() {
                Ok(t) => t,
                Err(e) => break failure("discovery", e),
            };
            let cancelled = stop();
            if cancelled || config.deadline_ns.is_some_and(|d| tick >= d) {
                if !cancelled {
                    if let Some(previous) = last.take() {
                        break previous;
                    }
                }
                let outcome = if cancelled { "stopped" } else { "duration" };
                break GenerationReport {
                    stage: "discovery",
                    outcome,
                    ..Default::default()
                };
            }
            if tick >= end {
                break last
                    .take()
                    .unwrap_or_else(|| failure("discovery", "eye discovery deadline expired"));
            }
            let mut wake_error = None;
            if let Some(hid) = verified.take() {
                let ready = Duration::from_nanos(end - tick).min(config.acquisition.io_timeout);
                match hid.start(ready) {
                    Ok(w) => worker = Some(w),
                    Err(e) => break hid_failure("wake", &e),
                }
            } else if use_wake && worker.is_none() {
                match VerifiedWake::open(
                    platform.hid(),
                    &config.acquisition.sysfs_root,
                    config.acquisition.hub.as_deref(),
                    bound_port,
                    bound_serial,
                ) {
                    Ok(hid) => {
                        // Inspect stop and deadlines again after the fd checks
                        // and before submitting the first status request.
                        verified = Some(hid);
                        continue;
                    }
                    Err(e) if e.is_missing_or_open_denied() => wake_error = Some(e),
                    Err(e) => break hid_failure("wake", &e),
                }
            }
            let report = if let Some(error) = wake_error.as_ref().filter(|_| bound_port.is_some()) {
                // A previously paired HID must verify before USB can start.
                // Missing and unplugged HIDs enter outer reconnect; a freshly
                // enumerated but inaccessible node gets this acquisition window.
                if !error.is_open_permission() {
                    break hid_failure("wake", error);
                }
                hid_failure("wake", error)
            } else {
                let child = match output.generation() {
                    Ok(p) => p,
                    Err(e) => break failure("reserve_output", e),
                };
                // Enumeration can have its own longer timeout. Renew the
                // handshake budget only while no device commands have been sent.
                config.acquisition.startup.deadline_ns = tick.saturating_add(startup_budget);
                let r = run_with_worker(
                    config.clone(),
                    platform.usb(),
                    child,
                    worker.as_ref(),
                    now,
                    stop,
                );
                if !r.wait_for_usb {
                    break r;
                }
                if config.acquisition.sysfs_name.is_none() {
                    config.acquisition.sysfs_name.clone_from(&r.topology);
                }
                if let Some(error) = wake_error
                    .as_ref()
                    .filter(|e| r.usb_missing && !e.is_missing())
                {
                    hid_failure("wake", error)
                } else {
                    r
                }
            };
            let tick = match now() {
                Ok(t) => t,
                Err(e) => break failure("discovery", e),
            };
            let remaining = end.saturating_sub(tick);
            if remaining == 0 {
                break report;
            }
            last = Some(report);
            platform.sleep(Duration::from_nanos(remaining).min(Duration::from_millis(200)));
        };
        if let Some(w) = worker {
            if let Err(e) = w.stop() {
                merge_hid_failure(&mut result, "stop_keepalive", &e);
            }
            result.hid = Some(w.snapshot());
            result.hid_port = Some(w.port.clone());
            result.hid_serial = Some(w.serial.clone());
        }
        result
    }
}

fn run_with_worker<H: sranipal_hid::sys::Kernel + 'static>(
    config: GenerationConfig,
    usb: impl sranipal_usb::sys::Kernel,
    output: EyePublisher,
    worker: Option<&Wake<H>>,
    now: &mut impl FnMut() -> Result<u64>,
    stop: &mut impl FnMut() -> bool,
) -> GenerationReport {
    let mut failed = None;
    let mut report = run_reserved_generation(config, usb, output, now, &mut || {
        if failed.is_none() {
            failed = worker.and_then(|w| w.check().err());
        }
        failed.is_some() || stop()
    });
    if let Some(e) = failed {
        merge_hid_failure(&mut report, "keepalive", &e);
    }
    report
}

// Preserve USB uncertainty and cleanup errors. A separate HID failure must
// never turn a fatal generation into a candidate for automatic reconnection.
fn merge_hid_failure(report: &mut GenerationReport, stage: &'static str, e: &WakeError) {
    let hid = hid_failure(stage, e);
    let mut outcome = hid.outcome;
    if let Some(earlier) = &mut report.error {
        // Preserve any earlier terminal error and record a second, different
        // failure (for example, an interface loss followed by a join timeout).
        if report.outcome == "error" && !report.usb_missing {
            outcome = "error";
        }
        let detail = hid.error.unwrap();
        if !earlier.contains(&detail) {
            earlier.push_str(&format!("; {stage}: {detail}"));
        }
    } else {
        report.stage = stage;
        report.error = hid.error;
    }
    report.outcome = outcome;
    report.usb_missing = false;
    report.wait_for_usb = false;
}
