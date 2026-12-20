//! Own the SDK writer across device generations and bind reconnections to the
//! tracker that reached streaming. The per-generation runner owns USB and HID.
use crate::{
    eye_device::{GenerationConfig, GenerationReport},
    publication::EyePublisher,
    Error, Result,
};
use sranipal_core::eye_reconnect::{Identity, Start, Supervisor};
use std::{io, time::Duration};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub enum RecoveryMode {
    #[default]
    Once,
    AfterStreaming,
    Explicit,
}

#[derive(Clone, Copy, Debug)]
pub struct RecoveryConfig {
    pub mode: RecoveryMode,
    /// Zero permits unlimited attempts, bounded by stop or the overall duration.
    pub max_retries: u64,
    pub interval: Duration,
}

impl Default for RecoveryConfig {
    fn default() -> Self {
        Self {
            mode: RecoveryMode::Once,
            max_retries: 0,
            interval: Duration::from_secs(1),
        }
    }
}

impl RecoveryConfig {
    pub fn validate(&self, config: &GenerationConfig) -> Result<()> {
        if self.interval.is_zero() {
            return Err(Error::Invalid("eye reconnect interval must be positive"));
        }
        if self.mode == RecoveryMode::Explicit
            && (config.acquisition.startup.expected_serial.is_none()
                || (config.acquisition.sysfs_name.is_none() && config.acquisition.hub.is_none()))
        {
            return Err(Error::Invalid(
                "explicit eye reconnect requires a USB port or hub and a unit serial",
            ));
        }
        Ok(())
    }
}

fn storage_identity(report: &GenerationReport) -> Result<Identity> {
    let usb_port = report.topology.clone().ok_or(Error::Invalid(
        "streaming eye tracker has no verified USB port",
    ))?;
    let unit_serial = report.unit_serial.clone().ok_or(Error::Invalid(
        "streaming eye tracker has no verified serial",
    ))?;
    if report.hid_serial.is_some() != report.hid_port.is_some() {
        return Err(Error::Invalid("incomplete streaming eye HID identity"));
    }
    Ok(Identity {
        usb_port,
        unit_serial,
        hid_port: report.hid_port.clone(),
        hid_serial: report.hid_serial.clone(),
    })
}

fn remaining(deadline_ns: Option<u64>, now: u64) -> Option<Duration> {
    deadline_ns.map(|end| Duration::from_nanos(end.saturating_sub(now)))
}

fn core_error(error: sranipal_core::eye_reconnect::Error) -> Error {
    io::Error::other(format!("eye reconnect policy: {error:?}")).into()
}

/// `attempt` receives the remaining duration, a refreshed startup deadline and
/// the bound USB selection. Its HID adapter must verify the bound HTC identity
/// before a status request. A returning USB unit is checked during negotiation.
pub fn supervise<C, S>(
    mut config: GenerationConfig,
    recovery: RecoveryConfig,
    now_ns: &mut C,
    stop: &mut S,
    mut sleep: impl FnMut(Duration),
    mut attempt: impl FnMut(
        GenerationConfig,
        Option<&Identity>,
        EyePublisher,
        &mut C,
        &mut S,
    ) -> GenerationReport,
) -> GenerationReport
where
    C: FnMut() -> Result<u64>,
    S: FnMut() -> bool,
{
    let mut report = GenerationReport {
        outcome: "error",
        stage: "configure",
        ..Default::default()
    };
    let result = (|| -> Result<()> {
        recovery.validate(&config)?;
        let start = now_ns()?;
        config
            .acquisition
            .validate(start)
            .map_err(io::Error::other)?;
        if config.duration.is_some_and(|d| d.is_zero()) {
            return Err(Error::Invalid("duration must be positive"));
        }
        let deadline_ns = match config.deadline_ns {
            Some(end) => Some(end),
            None => config
                .duration
                .map(|d| {
                    u64::try_from(d.as_nanos())
                        .ok()
                        .and_then(|ns| start.checked_add(ns))
                        .ok_or(Error::Invalid("eye duration exceeds monotonic clock range"))
                })
                .transpose()?,
        };
        if stop() {
            report.outcome = "stopped";
            return Ok(());
        }
        let learn = recovery.mode == RecoveryMode::AfterStreaming;
        let mut policy =
            Supervisor::new(learn, recovery.max_retries, recovery.interval.as_secs_f64())
                .map_err(core_error)?;
        let startup_budget = config.acquisition.startup.deadline_ns.saturating_sub(start);
        report.stage = "reserve_output";
        let lease = EyePublisher::new(&config.frame_dir)?;
        report.stage = "load_eye_model";
        config.prepare_eye_model()?;
        loop {
            let now = now_ns()?;
            let time_left = remaining(deadline_ns, now);
            match Supervisor::start(stop(), false, time_left.map(|t| t.as_secs_f64()))
                .map_err(core_error)?
            {
                Start::Stop(_) => {
                    report.outcome = "stopped";
                    report.error = None;
                    return Ok(());
                }
                Start::Expired => {
                    if report.generations == 0 {
                        report.outcome = "duration";
                        return Ok(());
                    }
                    return Err(Error::Invalid(
                        "eye reconnect duration expired before recovery",
                    ));
                }
                Start::Run => {}
            }
            let mut generation = config.clone();
            generation.deadline_ns = deadline_ns;
            generation.duration = time_left;
            generation.require_bindable_serial = learn;
            if report.generations > 0 {
                generation.acquisition.startup.deadline_ns = now.saturating_add(startup_budget);
            }
            if let Some(bound) = policy.identity() {
                generation.acquisition.sysfs_name = Some(bound.usb_port.clone());
                generation.acquisition.startup.expected_serial = Some(bound.unit_serial.clone());
            }
            let count = report
                .generations
                .checked_add(1)
                .ok_or(Error::Invalid("eye generation counter exhausted"))?;
            let previous_frames = report.total_frames_published;
            report = attempt(
                generation,
                policy.identity(),
                lease.generation()?,
                now_ns,
                stop,
            );
            if let Some(factor) = report.gaze_sensitivity {
                config.gaze_sensitivity = factor;
            }
            report.generations = count;
            report.reconnect_attempts = policy.attempts();
            report.total_frames_published = previous_frames.saturating_add(report.frames_published);
            if report.established && learn && policy.identity().is_none() {
                policy
                    .bind_streaming(storage_identity(&report)?)
                    .map_err(core_error)?;
            }
            if recovery.mode == RecoveryMode::Once
                || !(matches!(report.outcome, "disconnected" | "missing") || report.usb_missing)
            {
                return Ok(());
            }
            if report.frequency_write_unconfirmed
                || report.calibration_write_unconfirmed
                || report.subscription_unconfirmed
            {
                let cause = report.error.as_deref().unwrap_or("eye device disconnected");
                return Err(io::Error::other(format!(
                    "{cause}; cannot reconnect after an unconfirmed device write"
                ))
                .into());
            }
            if report.calibration_session_unresolved {
                return Err(io::Error::other(
                    "cannot reconnect while the previous eye calibration is unresolved",
                )
                .into());
            }
            let now = now_ns()?;
            let delay = policy
                .retry(remaining(deadline_ns, now).map(|t| t.as_secs_f64()))
                .map_err(core_error)?;
            let Some(seconds) = delay else { return Ok(()) };
            report.reconnect_attempts = policy.attempts();
            report.stage = "reconnect_wait";
            let wait = Duration::try_from_secs_f64(seconds)
                .map_err(|_| Error::Invalid("invalid eye reconnect delay"))?;
            let delay_ns = u64::try_from(wait.as_nanos()).unwrap_or(u64::MAX);
            let resume = now
                .saturating_add(delay_ns)
                .min(deadline_ns.unwrap_or(u64::MAX));
            loop {
                if stop() {
                    report.outcome = "stopped";
                    report.error = None;
                    return Ok(());
                }
                let left = resume.saturating_sub(now_ns()?);
                if left == 0 {
                    break;
                }
                sleep(Duration::from_nanos(left).min(Duration::from_millis(100)));
            }
        }
    })();
    if let Err(e) = result {
        report.outcome = "error";
        report.error = Some(e.to_string());
    }
    report
}

#[cfg(test)]
mod tests;
