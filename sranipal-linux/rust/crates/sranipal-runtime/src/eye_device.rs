//! One connected wearable eye producer, from exclusive SDK output ownership to
//! acknowledged USB shutdown. The caller supplies the kernel and monotonic clock.
mod controls;
mod settings;
pub use crate::eye_calibration::CalibrationApi;
use crate::{
    eye_acquisition::{acquire, AcquisitionConfig, Cause, Stage},
    eye_events::Association,
    eye_link::{RequestError, SessionTransport},
    eye_processing::EyeBypass,
    eye_shutdown::ShutdownError,
    eye_startup::{
        CalibrationPolicy, ImageSubscription, StartupConfig, StartupError, WearableStartup,
    },
    eye_stream::{
        driver::{DriverError, EyeDriver, ShutdownConfig},
        EyeFramePipeline, EyeStream, LiveEyeModel, StreamConfig,
    },
    publication::EyePublisher,
    Error, Result,
};
use serde::Serialize;
pub use settings::setting_directory;
use sranipal_core::{
    startup_metadata::{MetadataUpdate, StartupMetadata},
    wire::Mode,
};
use sranipal_usb::{discovery, sys::Kernel, ClockMethod, Kind};
use std::{error::Error as StdError, path::PathBuf, time::Duration};

#[derive(Clone)]
pub struct GenerationConfig {
    pub frame_dir: PathBuf,
    pub acquisition: AcquisitionConfig,
    pub calibration_api: CalibrationApi,
    /// Request the advertised stereo stream and use the eye model under this asset root.
    pub eye_image_assets: Option<PathBuf>,
    eye_model: Option<LiveEyeModel>,
    hosted_camera: crate::eye_processing::SharedCamera,
    /// Maximum lifetime including discovery and startup. Shutdown gets its own deadline.
    pub duration: Option<Duration>,
    /// Absolute end of a supervised run, including previous wake and retry delays.
    pub deadline_ns: Option<u64>,
    pub(crate) require_bindable_serial: bool,
    pub(crate) gaze_sensitivity: f64,
    time_sync_attempts: u32,
}

impl GenerationConfig {
    /// Wearable defaults shared by the standalone producer and transport replays.
    /// Pass the per-user frequency directory to restore a saved gaze rate.
    pub fn wearable(
        frame_dir: PathBuf,
        sysfs_root: PathBuf,
        now_ns: u64,
        frequency_dir: Option<PathBuf>,
    ) -> Result<Self> {
        Ok(Self {
            frame_dir,
            calibration_api: CalibrationApi::Off,
            eye_image_assets: None,
            eye_model: None,
            hosted_camera: Default::default(),
            duration: None,
            deadline_ns: None,
            require_bindable_serial: false,
            gaze_sensitivity: crate::eye_stream::gaze::DEFAULT_SENSITIVITY,
            time_sync_attempts: 1,
            acquisition: AcquisitionConfig {
                sysfs_root,
                sysfs_name: None,
                hub: None,
                io_timeout: Duration::from_millis(250),
                startup: StartupConfig {
                    expected_serial: None,
                    discover_streams: true,
                    wearable_fields: Vec::new(),
                    request_timeout: 30.,
                    deadline_ns: limit(now_ns, Duration::from_secs(60))?,
                },
                calibration: CalibrationPolicy::Off,
                frequency_dir,
            },
        })
    }
    pub(crate) fn prepare_eye_model(&mut self) -> Result<()> {
        if self.eye_model.is_none() {
            self.eye_model = self
                .eye_image_assets
                .as_deref()
                .map(LiveEyeModel::load)
                .transpose()?;
        }
        Ok(())
    }

    pub fn set_time_sync_attempts(&mut self, attempts: u32) -> Result<()> {
        if !(1..=999).contains(&attempts) {
            return Err(Error::Invalid(
                "time-sync attempts must be between 1 and 999",
            ));
        }
        self.time_sync_attempts = attempts;
        Ok(())
    }
}

#[derive(Debug, Default, Serialize)]
pub struct GenerationReport {
    pub outcome: &'static str,
    pub stage: &'static str,
    pub error: Option<String>,
    pub topology: Option<String>,
    pub device_info: Vec<(String, String)>,
    pub channel: Option<u32>,
    pub unit_serial: Option<String>,
    pub hid_port: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hid: Option<crate::eye_wake::WakeStats>,
    /// Used to verify the returning HTC interface. The HID identifier is private.
    #[serde(skip)]
    pub hid_serial: Option<Vec<u8>>,
    pub established: bool,
    /// Host property carried across verified reattachments. The new camera's
    /// filter history and enable bit are independent of this retained value.
    #[serde(skip)]
    pub(crate) gaze_sensitivity: Option<f64>,
    /// The outer device-wait loop can retry only before any device command.
    #[serde(skip)]
    pub(crate) wait_for_usb: bool,
    #[serde(skip)]
    pub(crate) usb_missing: bool,
    pub generations: u64,
    pub reconnect_attempts: u64,
    pub total_frames_published: u64,
    pub clock_method: Option<&'static str>,
    pub calibration_outcome: Option<&'static str>,
    pub calibration_rejection_status: Option<u32>,
    pub frequency_outcome: Option<&'static str>,
    pub subscription_unconfirmed: bool,
    pub calibration_write_unconfirmed: bool,
    /// A live calibration may have changed the tracker and has not been settled.
    pub calibration_session_unresolved: bool,
    pub frequency_write_unconfirmed: bool,
    /// Last rate observed while this generation was open. The retired stream
    /// clears its live observation; this is the historical run summary.
    pub notified_output_frequency: Option<f32>,
    pub rejected_frequency_notifications: u64,
    pub frames_published: u64,
    pub wearable_events: u64,
    /// Value at the latest streaming snapshot.
    pub wearable_convergence: Option<crate::eye_events::WearableConvergence>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub image_subscription: Option<ImageSubscription>,
    pub startup_image_events: u64,
    pub image_events: u64,
    pub rejected_image_events: u64,
    pub stereo_pairs: u64,
    pub image_model_runs: u64,
    pub image_cache_hits: u64,
    pub unsynchronized_measurements: u64,
    pub shutdown_acknowledged: bool,
}

fn limit(now: u64, duration: Duration) -> Result<u64> {
    u64::try_from(duration.as_nanos())
        .ok()
        .and_then(|n| now.checked_add(n))
        .ok_or(Error::Invalid("eye deadline exceeds monotonic clock range"))
}

fn requested_stop(
    now: u64,
    until: Option<u64>,
    stop: &mut impl FnMut() -> bool,
) -> Option<&'static str> {
    if stop() {
        Some("stopped")
    } else if until.is_some_and(|end| now >= end) {
        Some("duration")
    } else {
        None
    }
}

fn startup_disconnected(error: &StartupError) -> bool {
    matches!(error, StartupError::Usb(e) | StartupError::Request(RequestError::Usb(e)) if e.kind == Kind::Disconnected)
}

fn driver_disconnected(error: &DriverError) -> bool {
    match error {
        DriverError::Usb(e) | DriverError::Shutdown(ShutdownError::Usb(e)) => {
            e.kind == Kind::Disconnected
        }
        // A failed output cleanup can leave the previous SDK frame visible.
        // Propagate that failure before permitting another generation.
        DriverError::Cleanup { .. } => false,
        _ => false,
    }
}

impl GenerationReport {
    fn stream_snapshot(&mut self, stream: &EyeStream) {
        let stats = stream.stats();
        self.frames_published = stats.frames_published;
        self.wearable_events = stats.streaming_wearable_events;
        self.wearable_convergence = stream.wearable_convergence();
        self.image_events = stats.streaming_image_events;
        self.image_model_runs = stats.image_model_runs;
        self.image_cache_hits = stats.image_cache_hits;
        self.rejected_image_events = stream.event_stats().rejected_image_events;
        self.stereo_pairs = stream.event_stats().stereo_pairs;
        self.unsynchronized_measurements = stats.unsynchronized_measurements;
        let reported = stream.reported_frequency();
        if let Some(hz) = reported.hz {
            self.notified_output_frequency = Some(hz);
        }
        self.rejected_frequency_notifications = reported.rejected;
    }

    fn handle_driver_error(&mut self, error: DriverError) -> DriverError {
        if driver_disconnected(&error) {
            self.outcome = "disconnected";
        }
        error
    }

    fn stop_startup(
        &mut self,
        reason: &'static str,
        owner: &mut WearableStartup<impl SessionTransport>,
        deadline_ns: u64,
    ) -> std::result::Result<&'static str, Box<dyn StdError>> {
        if self.calibration_write_unconfirmed || self.frequency_write_unconfirmed {
            return Err(
                Error::Invalid("eye startup ended with an unconfirmed settings write").into(),
            );
        }
        self.stage = "close_startup_channel";
        owner
            .close_before_streaming(deadline_ns)
            .inspect_err(|error| {
                if startup_disconnected(error) {
                    self.outcome = "disconnected";
                }
            })?;
        self.stage = "closed";
        Ok(reason)
    }
}

/// Run precisely one device generation. A failed or interrupted handshake
/// retires the connection without replaying a potentially accepted write.
pub fn run_generation<K: Kernel>(
    config: GenerationConfig,
    kernel: K,
    now_ns: &mut impl FnMut() -> Result<u64>,
    stop_requested: &mut impl FnMut() -> bool,
) -> GenerationReport {
    generation(config, kernel, None, now_ns, stop_requested)
}

/// Use a publication lease reserved before wake-up or a recovery delay.
pub fn run_reserved_generation<K: Kernel>(
    config: GenerationConfig,
    kernel: K,
    output: EyePublisher,
    now_ns: &mut impl FnMut() -> Result<u64>,
    stop_requested: &mut impl FnMut() -> bool,
) -> GenerationReport {
    generation(config, kernel, Some(output), now_ns, stop_requested)
}

fn generation<K: Kernel>(
    config: GenerationConfig,
    kernel: K,
    output: Option<EyePublisher>,
    now_ns: &mut impl FnMut() -> Result<u64>,
    stop_requested: &mut impl FnMut() -> bool,
) -> GenerationReport {
    let mut report = GenerationReport {
        outcome: "error",
        stage: "reserve_output",
        ..Default::default()
    };
    match run(config, kernel, output, now_ns, stop_requested, &mut report) {
        Ok(reason) => report.outcome = reason,
        Err(error) => report.error = Some(error.to_string()),
    }
    report.generations = 1;
    report.total_frames_published = report.frames_published;
    report
}

fn run<K: Kernel>(
    mut config: GenerationConfig,
    kernel: K,
    output: Option<EyePublisher>,
    now_ns: &mut impl FnMut() -> Result<u64>,
    stop: &mut impl FnMut() -> bool,
    report: &mut GenerationReport,
) -> std::result::Result<&'static str, Box<dyn StdError>> {
    let start = now_ns()?;
    if config.duration.is_some_and(|d| d.is_zero()) {
        return Err(Error::Invalid("duration must be positive").into());
    }
    let until = match config.deadline_ns {
        Some(end) => Some(end),
        None => config.duration.map(|d| limit(start, d)).transpose()?,
    };
    if let Some(reason) = requested_stop(start, until, stop) {
        return Ok(reason);
    }
    let output = match output {
        Some(output) => output,
        None => EyePublisher::new(&config.frame_dir)?,
    };
    report.stage = "load_eye_model";
    config.prepare_eye_model()?;
    let image_pipeline = config
        .eye_model
        .as_ref()
        .map(LiveEyeModel::take)
        .transpose()?;
    report.stage = "acquisition";
    let io_ns = u64::try_from(config.acquisition.io_timeout.as_nanos())
        .map_err(|_| Error::Invalid("eye I/O timeout exceeds monotonic clock range"))?;
    let request_timeout = config.acquisition.startup.request_timeout;
    let hard_start = config.acquisition.startup.deadline_ns;
    let startup_end = until.unwrap_or(u64::MAX).min(hard_start);
    config.acquisition.startup.deadline_ns = startup_end;
    let now = now_ns()?;
    if let Some(reason) = requested_stop(now, until, stop) {
        return Ok(reason);
    }
    let mut device = match acquire(kernel, config.acquisition, now_ns, stop) {
        Ok(device) => device,
        Err(error) => {
            report.topology.clone_from(&error.selected_topology);
            let open_kind = match &error.cause {
                Cause::Usb(e) if error.stage == Stage::Open => Some(e.kind),
                _ => None,
            };
            report.usb_missing =
                matches!(error.cause, Cause::Discovery(discovery::Error::NotFound))
                    || open_kind == Some(Kind::NodeMissing);
            report.wait_for_usb = report.usb_missing
                || matches!(open_kind, Some(Kind::Permission | Kind::Disconnected));
            if matches!(error.cause, Cause::Stopped) {
                return Ok("stopped");
            }
            if error.is_disconnected() {
                report.outcome = "disconnected";
            }
            if error.stage != Stage::Close
                && until == Some(startup_end)
                && (error.is_deadline()
                    || (error.may_end_at_duration() && now_ns()? >= startup_end))
            {
                return Ok("duration");
            }
            return Err(error.into());
        }
    };
    report.topology = Some(device.candidate.topology);
    report.device_info = device.device_info;
    report.channel = Some(device.channel);
    report.clock_method = Some(match device.clock_method {
        ClockMethod::Ctrl1 => "ctrl1",
        ClockMethod::Legacy => "legacy",
    });
    let mode = Mode::Platform(device.channel);
    report.stage = "startup";
    if image_pipeline.is_some() {
        device.startup.request_camera_images()?;
        report.image_subscription = device.startup.image_subscription();
    }
    // Starting more work is bounded by startup_end. The device's reply to
    // an already issued subscribe is still eligible until its original hard
    // handshake and per-request deadlines, even if the run duration expires.
    device.startup.set_subscription_reply_limit(hard_start);
    let mut stopping = None;
    let mut poll_limit = startup_end;
    let handoff = loop {
        let now = now_ns()?;
        if stopping.is_none() {
            if let Some(reason) = requested_stop(now, until, stop) {
                device.startup.finish_pending_subscription_only();
                if !device.startup.subscription_unconfirmed() {
                    return report.stop_startup(
                        reason,
                        &mut device.startup,
                        now_ns()?.saturating_add(io_ns),
                    );
                }
                // A written subscribe may already be active on the device.
                // Resolve this exact request before deciding whether to unsubscribe.
                stopping = Some(reason);
                report.stage = "confirm_subscription";
                poll_limit = limit(now, Duration::from_secs(3))?.min(hard_start);
                device.startup.set_subscription_reply_limit(poll_limit);
            }
        }
        let awaiting_image_ack =
            device.startup.image_subscription() == Some(ImageSubscription::Negotiating);
        let turn = device.startup.poll_with_stop_cleanup(
            now_ns,
            now.saturating_add(io_ns).min(poll_limit),
            true,
        );
        report.image_subscription = device.startup.image_subscription();
        report.subscription_unconfirmed = device.startup.subscription_unconfirmed();
        let calibration = device.startup.calibration_status();
        report.calibration_outcome = Some(calibration.outcome);
        report.calibration_rejection_status = calibration.rejection_status;
        report.calibration_write_unconfirmed = calibration.write_pending;
        let frequency = device.startup.frequency_status();
        report.frequency_outcome = Some(frequency.outcome);
        report.frequency_write_unconfirmed = frequency.write_unconfirmed;
        let observed = device.startup.reported_frequency();
        if let Some(hz) = observed.hz {
            report.notified_output_frequency = Some(hz);
        }
        report.rejected_frequency_notifications = observed.rejected;
        let turn = match turn {
            Err(
                error @ StartupError::Rejected {
                    opcode: crate::eye_startup::SUBSCRIBE,
                    ..
                },
            ) => {
                // A stop may also have arrived while the device was replying.
                let reason = match stopping {
                    Some(reason) => Some(reason),
                    None => requested_stop(now_ns()?, until, stop),
                };
                if let Some(reason) = reason {
                    return report.stop_startup(
                        reason,
                        &mut device.startup,
                        now_ns()?.saturating_add(io_ns),
                    );
                }
                return Err(error.into());
            }
            Err(error) if report.subscription_unconfirmed => {
                if startup_disconnected(&error) {
                    report.outcome = "disconnected";
                }
                return Err(std::io::Error::other(format!(
                    "wearable subscription was not confirmed: {error}"
                ))
                .into());
            }
            Err(StartupError::Deadline) if until == Some(startup_end) => {
                return report.stop_startup(
                    "duration",
                    &mut device.startup,
                    now_ns()?.saturating_add(io_ns),
                )
            }
            result => result.inspect_err(|error| {
                if startup_disconnected(error) {
                    report.outcome = "disconnected";
                }
            })?,
        };
        // The platform routes images only after its own subscribe reply. A
        // pre-ACK half must never pair with an image from the established stream.
        if awaiting_image_ack {
            report.startup_image_events += turn
                .startup_events
                .iter()
                .filter(|packet| {
                    let [kind, _, _, opcode, status] = packet.message.words;
                    kind == 0x53
                        && opcode == crate::eye_startup::LIMITED_IMAGE
                        && status == 0
                        && packet.direction & (1 << device.channel) != 0
                })
                .count() as u64;
        }
        if let Some(MetadataUpdate::Unit(unit)) = turn.metadata {
            if config.require_bindable_serial {
                StartupMetadata::validate_expected_serial(Some(&unit.serial)).map_err(|_| {
                    Error::Invalid("cannot bind reconnects without a usable unit serial")
                })?;
            }
            report.unit_serial = Some(unit.serial);
        }
        if turn.established {
            break if stopping.is_some() {
                Vec::new()
            } else {
                turn.streaming_events
            };
        }
    };
    let protocol_version = device.startup.protocol_version();
    let calibration_status = device.startup.calibration_status().clone();
    let mut ready = device.startup.into_established()?;
    if stopping.is_none() {
        match report.image_subscription {
            Some(ImageSubscription::Unavailable) => eprintln!(
                "Eye tracker did not advertise the stereo image stream. Using wearable gaze and blink data."
            ),
            Some(ImageSubscription::Rejected { status: 0x20000505 }) => eprintln!(
                "Eye tracker denied stereo images (0x20000505). Using wearable gaze and blink data."
            ),
            Some(ImageSubscription::Active) => eprintln!(
                "Eye tracker accepted the stereo image stream for camera-based eyelids."
            ),
            _ => {}
        }
    }
    let (association, mut pipeline) = match image_pipeline {
        Some(model) if ready.streams.contains(&crate::eye_startup::LIMITED_IMAGE) => {
            (Association::HtcBuffer, model)
        }
        _ => (
            Association::WearableOnly,
            EyeFramePipeline::load(Association::WearableOnly, None, EyeBypass::default())?,
        ),
    };
    pipeline.camera = config.hosted_camera.clone();
    let stream_config = StreamConfig {
        mode,
        association,
        allow_partial: true,
        arrival_limit: None,
        max_clock_age: None,
        bypass: EyeBypass::default(),
    };
    let stream = EyeStream::with_camera(
        stream_config,
        || Ok(output),
        pipeline,
        &ready.streams,
        ready.framer,
        Default::default(),
        config.gaze_sensitivity,
    )?
    .with_startup_frequency(ready.reported_frequency);
    let mut driver = EyeDriver::from_startup(
        stream,
        device.clock_method,
        2.,
        config.time_sync_attempts,
        handoff,
    )?;
    report.established = true;
    report.stage = "streaming";
    // Retire the parameter socket before beginning the device unsubscribe.
    // A local control failure still requires the usual acknowledged shutdown.
    let image_startup_error = ready.image_startup_error.take();
    let failure_stage = if image_startup_error.is_some() {
        "image_subscription"
    } else {
        "eye_parameters"
    };
    let reason = if let Some(reason) = stopping {
        Ok(reason)
    } else if let Some(error) = image_startup_error {
        Err(std::io::Error::other(error).into())
    } else {
        match controls::Controls::bind(
            &config.frame_dir,
            &config.calibration_api,
            report.unit_serial.as_deref(),
            protocol_version,
            request_timeout,
            &calibration_status,
        ) {
            Err(error) => Err(error),
            Ok(mut controls) => {
                let result = (|| -> std::result::Result<_, DriverError> {
                    if let Err(error) = driver.enable_hosted() {
                        return Ok(Err(error));
                    }
                    loop {
                        let now = now_ns()?;
                        if let Some(reason) = requested_stop(now, until, stop) {
                            break Ok(Ok(reason));
                        }
                        if let Err(error) = controls.service(&mut driver) {
                            break Ok(Err(error));
                        }
                        report.gaze_sensitivity = Some(driver.stream().gaze_sensitivity()?);
                        let end = now.saturating_add(io_ns).min(until.unwrap_or(u64::MAX));
                        let turn = controls.step(
                            &mut driver,
                            &mut ready.transport,
                            &mut ready.broker,
                            now_ns,
                            end,
                            mode,
                        );
                        controls.snapshot(report);
                        report.stream_snapshot(driver.stream());
                        turn?;
                    }
                })();
                controls.retire(&mut driver, &mut ready.broker, report);
                let result = result.map_err(|error| report.handle_driver_error(error))?;
                if report.calibration_session_unresolved {
                    return Err(Error::Invalid(
                        "eye acquisition stopped with unresolved device calibration",
                    )
                    .into());
                }
                result
            }
        }
    };
    report.stage = "shutdown";
    let now = now_ns()?;
    let deadline_ns = limit(now, Duration::from_secs(3))?;
    let shutdown = ShutdownConfig {
        outgoing: mode,
        request_timeout,
        deadline_ns,
        guard: Default::default(),
    };
    let mut closer = driver
        .start_shutdown(&mut ready.transport, &mut ready.broker, shutdown, now, None)
        .map_err(|e| report.handle_driver_error(e))?;
    loop {
        let turn_end = now_ns()?.saturating_add(io_ns).min(deadline_ns);
        if closer
            .poll(now_ns, turn_end)
            .map_err(|e| report.handle_driver_error(e))?
        {
            break;
        }
    }
    report.shutdown_acknowledged = true;
    report.stage = "closed";
    reason
        .inspect_err(|_| report.stage = failure_stage)
        .map_err(Into::into)
}
