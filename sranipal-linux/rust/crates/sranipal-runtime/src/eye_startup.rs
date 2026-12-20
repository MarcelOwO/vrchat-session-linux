//! Start ordinary wearable eye tracking on an already-open platform channel.
//! This owner stops if the device requires a separate authorization workflow.
mod frequency;
use frequency::FrequencySync;
pub use frequency::StartupFrequencyStatus;

use crate::{
    eye_link::{send_request, RequestError, RequestTiming, SessionTransport},
    eye_stream::ReportedFrequency,
    Error as RuntimeError,
};
use sranipal_core::{
    calibration::{
        profile::{self, Archive, StartupAction},
        profile_file,
        status::PROTOCOL_STATE_ERROR,
    },
    control,
    startup_metadata::{MetadataError, MetadataUpdate, StartupMetadata},
    wire::{
        self,
        broker::{Acceptance, Broker, Pending},
        Framer, Mode, Packet,
    },
};
use sranipal_usb::Error as UsbError;
use std::{fmt, io, path::PathBuf};

const PROTOCOL: u32 = 1000;
const ACCESS_STATE: u32 = 1600;
pub(crate) const SUBSCRIBE: u32 = 1220;
const WEARABLE: u32 = 0x505;
pub const LIMITED_IMAGE: u32 = 0x50b;
const PROTOCOL_UNAUTHORIZED: u32 = 0x20000505;

/// Outcome of requesting the platform's advertised limited eye image stream.
/// Only an empty success reply grants the acquisition loop a second stream.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum ImageSubscription {
    Requested,
    Unavailable,
    Negotiating,
    Active,
    Rejected { status: u32 },
    Canceled,
}
const CALIBRATION_START: u32 = 1010;
const CALIBRATION_STOP: u32 = 1020;
const CALIBRATION_APPLY: u32 = 1110;

#[derive(Debug, Clone, Default)]
pub enum CalibrationPolicy {
    #[default]
    Off,
    SavedProfile(PathBuf),
    Reference(PathBuf),
}

#[derive(Debug, Clone, serde::Serialize)]
pub struct StartupCalibrationStatus {
    pub outcome: &'static str,
    pub rejection_status: Option<u32>,
    pub write_pending: bool,
    pub device_profile_id: Option<u32>,
    pub profile_generation: u64,
    pub startup_profile_generation: Option<u64>,
    pub device_calibration_active: Option<bool>,
}

struct ProfileSync {
    policy: CalibrationPolicy,
    archive: Option<Archive>,
    wait_deadline: Option<f64>,
    status: StartupCalibrationStatus,
}

impl ProfileSync {
    fn new(policy: CalibrationPolicy) -> Self {
        Self {
            status: StartupCalibrationStatus {
                outcome: if matches!(policy, CalibrationPolicy::Off) {
                    "disabled"
                } else {
                    "pending"
                },
                write_pending: false,
                rejection_status: None,
                device_profile_id: None,
                profile_generation: 0,
                startup_profile_generation: None,
                device_calibration_active: None,
            },
            policy,
            archive: None,
            wait_deadline: None,
        }
    }

    fn load(&mut self, serial: Option<&str>) -> Result<(), StartupError> {
        let directory = match &self.policy {
            CalibrationPolicy::Off => return Ok(()),
            CalibrationPolicy::SavedProfile(path) | CalibrationPolicy::Reference(path) => path,
        };
        let serial = serial.ok_or(StartupError::Invalid("missing eye unit serial"))?;
        let path = profile_file::local_archive_path(directory, serial);
        match profile_file::read(&path, profile_file::FileKind::Archive) {
            Ok(bytes) => {
                let archive = Archive::decode(&bytes).map_err(StartupError::Profile)?;
                archive
                    .check_identity(serial)
                    .map_err(StartupError::Profile)?;
                if archive.profile_id().is_none() {
                    return Err(StartupError::Invalid(
                        "Local calibration archive lacks an observed profile ID",
                    ));
                }
                self.archive = Some(archive);
            }
            Err(profile_file::ReadError::Io(error)) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(StartupError::ProfileFile(error)),
        }
        Ok(())
    }

    fn local_id(&self) -> u32 {
        self.archive
            .as_ref()
            .and_then(Archive::profile_id)
            .unwrap_or(0)
    }

    fn observe(&mut self, packet: &Packet) {
        let [kind, _, _, opcode, status] = packet.message.words;
        if kind != 0x4e || status != 0 {
            return;
        }
        match opcode {
            1040 | 1050 => self.status.device_calibration_active = Some(opcode == 1040),
            3220 => {
                if let Ok(raw) = control::decode_reply(opcode, 0, &packet.message.payload) {
                    let id =
                        u32::from_le_bytes(raw.try_into().expect("profile codec returns one word"));
                    if self.status.device_profile_id != Some(id) {
                        self.status.profile_generation += 1;
                    }
                    self.status.device_profile_id = Some(id);
                }
            }
            _ => (),
        }
    }
}

#[derive(Clone)]
pub struct StartupConfig {
    pub expected_serial: Option<String>,
    pub discover_streams: bool,
    pub wearable_fields: Vec<u32>,
    /// Seconds to wait for each reply.
    pub request_timeout: f64,
    /// Absolute CLOCK_MONOTONIC deadline for the entire startup.
    pub deadline_ns: u64,
}

impl StartupConfig {
    pub(crate) fn prepare_subscription(&self, now_ns: u64) -> Result<Vec<u8>, StartupError> {
        if !self.request_timeout.is_finite() || self.request_timeout <= 0. {
            return Err(StartupError::Invalid("invalid eye startup request timeout"));
        }
        if self.deadline_ns <= now_ns {
            return Err(StartupError::Deadline);
        }
        StartupMetadata::validate_expected_serial(self.expected_serial.as_deref())
            .map_err(StartupError::Metadata)?;
        let fields = &self.wearable_fields;
        if fields.len() > 256 {
            return Err(StartupError::Codec(control::Error::Selection));
        }
        let mut args = WEARABLE.to_le_bytes().to_vec();
        args.extend((fields.len() as u32).to_le_bytes());
        for field in fields {
            args.extend(field.to_le_bytes());
        }
        control::command_payload(SUBSCRIBE, &args).map_err(StartupError::Codec)
    }
}

#[derive(Debug)]
pub enum StartupError {
    Invalid(&'static str),
    Request(RequestError),
    Codec(control::Error),
    Framing(wire::Error),
    Metadata(MetadataError),
    Profile(profile::Error),
    ProfileFile(profile_file::ReadError),
    Clock(RuntimeError),
    Usb(UsbError),
    Timeout {
        identity: u32,
        opcode: u32,
    },
    Deadline,
    Rejected {
        identity: u32,
        opcode: u32,
        status: u32,
    },
    AccessRequired {
        feature_id: u32,
    },
}

impl fmt::Display for StartupError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(reason) => f.write_str(reason),
            Self::Request(RequestError::ShortWrite { expected, written }) => write!(f, "eye startup write returned {written} of {expected} bytes; device outcome unknown"),
            Self::Request(reason) => write!(f, "eye startup request: {reason:?}"),
            Self::Codec(reason) => write!(f, "eye startup payload: {reason:?}"),
            Self::Framing(reason) => write!(f, "eye startup framing: {reason:?}"),
            Self::Metadata(reason) => reason.fmt(f),
            Self::Profile(reason) => reason.fmt(f),
            Self::ProfileFile(reason) => reason.fmt(f),
            Self::Clock(reason) => write!(f, "eye startup clock: {reason}"),
            Self::Usb(error) => write!(f, "eye startup USB {:?} (errno {})", error.kind, error.errno),
            Self::Timeout { identity, opcode } => write!(f, "eye startup request {identity}, opcode {opcode} timed out"),
            Self::Deadline => f.write_str("eye startup deadline expired"),
            Self::Rejected { identity, opcode, status } => write!(f, "device rejected eye startup request {identity}, opcode {opcode}, status {status:#x}"),
            Self::AccessRequired { feature_id } => write!(f, "device requires authorization for feature {feature_id}"),
        }
    }
}
impl std::error::Error for StartupError {}

pub struct Established<T> {
    pub transport: T,
    pub broker: Broker,
    pub framer: Framer,
    /// Acknowledged subscriptions, in device creation order.
    pub streams: Vec<u32>,
    /// A non-authorization refusal requires the generation owner to stop the
    /// already accepted wearable stream before returning this failure.
    pub(crate) image_startup_error: Option<StartupError>,
    /// Carry write uncertainty into the streaming owner for its reconnect policy.
    pub frequency_write_unconfirmed: bool,
    pub reported_frequency: ReportedFrequency,
}

#[derive(Debug, Default)]
pub struct StartupTurn {
    /// Notifications and stream packets preceding subscription. The caller can
    /// dispatch state notifications here without publishing early measurements.
    pub startup_events: Vec<Packet>,
    /// Index in startup_events at which the matching reply was processed.
    pub response_event_index: Option<usize>,
    pub metadata: Option<MetadataUpdate>,
    /// Packets after the accepted subscribe reply in the same transfer, ready
    /// for the established stream's feed_packets_with_dispatch entry point.
    pub streaming_events: Vec<Packet>,
    pub established: bool,
}

pub struct WearableStartup<T: SessionTransport> {
    link: Option<Established<T>>,
    config: StartupConfig,
    wearable_payload: Vec<u8>,
    image_subscription: Option<ImageSubscription>,
    subscription_reply_limit_ns: u64,
    subscription_unconfirmed: bool,
    pending: Option<Pending>,
    version: Option<u32>,
    access: Option<[u32; 3]>,
    metadata: Option<StartupMetadata>,
    serial: Option<String>,
    profile: ProfileSync,
    frequency: FrequencySync,
    reported_frequency: ReportedFrequency,
    established: bool,
}

fn seconds(ns: u64) -> f64 {
    ns as f64 / 1_000_000_000.
}

impl<T: SessionTransport> WearableStartup<T> {
    /// Takes ownership of the open channel. Failure or abandonment releases the
    /// transport and retires the original broker generation without replay.
    pub fn start(
        source: T,
        broker: Broker,
        framer: Framer,
        config: StartupConfig,
        now_ns: u64,
    ) -> Result<Self, StartupError> {
        Self::start_with_calibration(
            source,
            broker,
            framer,
            config,
            now_ns,
            CalibrationPolicy::Off,
        )
    }

    pub fn start_with_calibration(
        source: T,
        broker: Broker,
        framer: Framer,
        config: StartupConfig,
        now_ns: u64,
        policy: CalibrationPolicy,
    ) -> Result<Self, StartupError> {
        Self::start_with_settings(source, broker, framer, config, now_ns, policy, None)
    }

    pub fn start_with_settings(
        source: T,
        broker: Broker,
        framer: Framer,
        config: StartupConfig,
        now_ns: u64,
        policy: CalibrationPolicy,
        frequency_dir: Option<PathBuf>,
    ) -> Result<Self, StartupError> {
        let mut owner = Self {
            link: Some(Established {
                transport: source,
                broker,
                framer,
                streams: Vec::with_capacity(2),
                image_startup_error: None,
                frequency_write_unconfirmed: false,
                reported_frequency: ReportedFrequency::default(),
            }),
            subscription_reply_limit_ns: config.deadline_ns,
            config,
            wearable_payload: Vec::new(),
            image_subscription: None,
            subscription_unconfirmed: false,
            pending: None,
            version: None,
            access: None,
            metadata: None,
            serial: None,
            profile: ProfileSync::new(policy),
            frequency: FrequencySync::new(frequency_dir),
            reported_frequency: ReportedFrequency::default(),
            established: false,
        };
        let link = owner.link.as_ref().unwrap();
        if !matches!(link.framer.mode(), Mode::Platform(_)) || link.broker.info().2 != 0 {
            return Err(StartupError::Invalid(
                "eye startup needs an idle platform channel",
            ));
        }
        owner.wearable_payload = owner.config.prepare_subscription(now_ns)?;
        owner.send(PROTOCOL, seconds(now_ns))?;
        Ok(owner)
    }

    pub fn next_request(&self) -> Option<(u32, u32)> {
        self.pending.map(|p| (p.identity, p.opcode))
    }

    /// Opt in before polling startup. The ordinary catalogue and subscription
    /// requests leave feature authorization on the device.
    pub fn request_camera_images(&mut self) -> Result<(), StartupError> {
        if !matches!(
            self.pending,
            Some(Pending {
                opcode: PROTOCOL,
                ..
            })
        ) {
            return Err(StartupError::Invalid(
                "image selection requires a new eye startup",
            ));
        }
        self.config.discover_streams = true;
        self.image_subscription = Some(ImageSubscription::Requested);
        Ok(())
    }

    pub fn image_subscription(&self) -> Option<ImageSubscription> {
        self.image_subscription
    }

    /// Cancellation must still consume the reply to a written subscribe.
    /// Once that reply arrives, no additional stream request may be submitted.
    pub fn finish_pending_subscription_only(&mut self) {
        if self.image_subscription == Some(ImageSubscription::Requested) {
            self.image_subscription = Some(ImageSubscription::Canceled);
        }
    }

    /// The run watchdog may stop new commands earlier than the original
    /// handshake deadline. Only a previously submitted subscribe can use
    /// this separate bound; its broker ID and per-request expiry stay fixed.
    pub(crate) fn set_subscription_reply_limit(&mut self, hard_ns: u64) {
        self.subscription_reply_limit_ns = hard_ns;
    }

    pub fn subscription_unconfirmed(&self) -> bool {
        self.subscription_unconfirmed
    }

    fn response_limit_ns(&self, pending: Option<Pending>) -> u64 {
        if pending.is_some_and(|request| request.opcode == SUBSCRIBE) {
            self.subscription_reply_limit_ns
        } else {
            self.config.deadline_ns
        }
    }

    pub fn reported_frequency(&self) -> ReportedFrequency {
        self.reported_frequency
    }
    pub fn protocol_version(&self) -> Option<u32> {
        self.version
    }
    pub fn access_state(&self) -> Option<[u32; 3]> {
        self.access
    }

    /// Remains readable after a failed poll, including a lost calibration write.
    pub fn calibration_status(&self) -> &StartupCalibrationStatus {
        &self.profile.status
    }

    pub fn frequency_status(&self) -> &StartupFrequencyStatus {
        &self.frequency.status
    }

    fn send(&mut self, opcode: u32, now: f64) -> Result<(), StartupError> {
        let payload = if opcode == SUBSCRIBE {
            if self.image_subscription == Some(ImageSubscription::Negotiating) {
                let args = [LIMITED_IMAGE.to_le_bytes(), 0u32.to_le_bytes()].concat();
                control::command_payload(opcode, &args).map_err(StartupError::Codec)?
            } else {
                std::mem::take(&mut self.wearable_payload)
            }
        } else if opcode == frequency::SET {
            self.frequency.set_payload()?
        } else {
            let args = if opcode == CALIBRATION_APPLY {
                self.profile
                    .archive
                    .as_ref()
                    .ok_or(StartupError::Invalid(
                        "missing calibration archive for apply",
                    ))?
                    .blob()
            } else {
                &[]
            };
            control::command_payload(opcode, args).map_err(StartupError::Codec)?
        };
        let link = self.link.as_mut().unwrap();
        let request = send_request(
            &mut link.transport,
            &mut link.broker,
            link.framer.mode(),
            opcode,
            payload,
            RequestTiming {
                now,
                timeout: self.config.request_timeout,
                deadline: seconds(self.config.deadline_ns),
            },
        );
        // Allocation and framing finish before the first transport write.
        let potentially_sent = !matches!(
            &request,
            Err(RequestError::Broker(_) | RequestError::Framing(_))
        );
        if opcode == SUBSCRIBE {
            self.subscription_unconfirmed = potentially_sent;
        } else if opcode == frequency::SET {
            self.frequency.status.write_unconfirmed = potentially_sent;
            self.frequency.status.outcome = if potentially_sent {
                "write_pending"
            } else {
                "not_submitted"
            };
        }
        self.pending = Some(request.map_err(StartupError::Request)?);
        Ok(())
    }

    fn check_time(&self, now_ns: u64, pending: Option<Pending>) -> Result<(), StartupError> {
        if now_ns >= self.response_limit_ns(pending) {
            return Err(StartupError::Deadline);
        }
        if let Some(request) = pending {
            if !matches!(request.opcode, frequency::QUERY | frequency::SET)
                && seconds(now_ns) >= request.deadline
            {
                return Err(StartupError::Timeout {
                    identity: request.identity,
                    opcode: request.opcode,
                });
            }
        } else if self
            .profile
            .wait_deadline
            .is_some_and(|limit| seconds(now_ns) >= limit)
        {
            return Err(StartupError::Invalid(
                "No tracker calibration profile ID observed before startup deadline",
            ));
        }
        Ok(())
    }

    // Frequency sync is best effort. Once its request expires, retire the ID and
    // subscribe. Keep decoding any remaining bytes in this read, including a
    // fragmented late reply, but accept no response to the newly sent subscribe.
    fn expire_frequency(
        &mut self,
        pending: Option<Pending>,
        now: f64,
    ) -> Result<Option<Pending>, StartupError> {
        let Some(request) = pending else {
            return Ok(None);
        };
        if !matches!(request.opcode, frequency::QUERY | frequency::SET) || now < request.deadline {
            return Ok(pending);
        }
        if self.link.as_mut().unwrap().broker.cancel(request.identity) != Some(request) {
            return Err(StartupError::Invalid(
                "eye startup frequency request lost broker ownership",
            ));
        }
        self.pending = None;
        self.frequency.expire();
        self.send(SUBSCRIBE, now)?;
        Ok(None)
    }

    /// Poll one bulk transfer. A turn deadline can yield without expiring the
    /// pending request. All replies in a read are classified against the ID
    /// that was pending at arrival, including a read that starts streaming.
    pub fn poll(
        &mut self,
        now_ns: &mut impl FnMut() -> crate::Result<u64>,
        turn_deadline_ns: u64,
    ) -> Result<StartupTurn, StartupError> {
        self.poll_with_stop_cleanup(now_ns, turn_deadline_ns, false)
    }

    /// A generation supervisor can explicitly close a confirmed platform
    /// channel on cooperative cancellation. Retain ownership after a deadline
    /// or a definitive subscribe refusal only when no write is uncertain.
    pub(crate) fn poll_with_stop_cleanup(
        &mut self,
        now_ns: &mut impl FnMut() -> crate::Result<u64>,
        turn_deadline_ns: u64,
        preserve_for_stop: bool,
    ) -> Result<StartupTurn, StartupError> {
        if self.established {
            return Ok(StartupTurn {
                established: true,
                ..Default::default()
            });
        }
        if self.link.is_none() || (self.pending.is_none() && self.profile.wait_deadline.is_none()) {
            return Err(StartupError::Invalid("eye startup has no pending request"));
        }
        let mut result = self.poll_request(self.pending, now_ns, turn_deadline_ns);
        if !preserve_for_stop {
            if let Some(error) = self
                .link
                .as_mut()
                .and_then(|link| link.image_startup_error.take())
            {
                result = Err(error);
            }
        }
        if let Err(error) = &result {
            let can_close = preserve_for_stop
                && self.can_close_before_streaming()
                && matches!(
                    error,
                    StartupError::Deadline
                        | StartupError::Rejected {
                            opcode: SUBSCRIBE,
                            ..
                        }
                );
            if !can_close {
                self.abort();
            }
        }
        result
    }

    fn poll_request(
        &mut self,
        pending: Option<Pending>,
        now_ns: &mut impl FnMut() -> crate::Result<u64>,
        turn_deadline_ns: u64,
    ) -> Result<StartupTurn, StartupError> {
        let now = now_ns().map_err(StartupError::Clock)?;
        self.check_time(now, pending)?;
        let mut turn = StartupTurn::default();
        if now >= turn_deadline_ns {
            return Ok(turn);
        }
        let deadline = seconds(turn_deadline_ns.min(self.response_limit_ns(pending))).min(
            pending
                .map(|request| request.deadline)
                .or(self.profile.wait_deadline)
                .unwrap(),
        );
        let link = self.link.as_mut().unwrap();
        // An ordinary deadline-bound usbfs read at an expired deadline leaves
        // completed URBs queued. Consume ready input against the old identity
        // before the gaze subscription is sent, without waiting again.
        let frequency_expired = |instant| {
            pending.is_some_and(|p| {
                matches!(p.opcode, frequency::QUERY | frequency::SET)
                    && seconds(instant) >= p.deadline
            })
        };
        let read_ready = frequency_expired(now);
        let raw = if read_ready {
            link.transport.try_read_bulk(seconds(now))
        } else {
            link.transport.read_bulk(deadline)
        }
        .map_err(StartupError::Usb)?;
        let mut packets = link
            .framer
            .feed(raw.as_deref().unwrap_or_default())
            .map_err(StartupError::Framing)?;
        let mut now = now_ns().map_err(StartupError::Clock)?;
        self.check_time(now, pending)?;
        if raw.is_none() && !read_ready && frequency_expired(now) {
            // The caller entered just before expiry but the kernel may have
            // reached the deadline before its first poll. Reap any completed
            // input before retiring the old ID, then recheck the overall limit.
            let link = self.link.as_mut().unwrap();
            let ready = link
                .transport
                .try_read_bulk(seconds(now))
                .map_err(StartupError::Usb)?;
            packets = link
                .framer
                .feed(ready.as_deref().unwrap_or_default())
                .map_err(StartupError::Framing)?;
            now = now_ns().map_err(StartupError::Clock)?;
            self.check_time(now, pending)?;
        }
        let pending = self.expire_frequency(pending, seconds(now))?;
        for packet in packets {
            let [kind, identity, _, opcode, status] = packet.message.words;
            if kind == 0x53 || kind == 0x4e {
                if self.established {
                    turn.streaming_events.push(packet);
                } else {
                    self.profile.observe(&packet);
                    self.reported_frequency.observe(&packet);
                    if self.profile.wait_deadline.is_some()
                        && self.profile.status.device_profile_id.is_some()
                    {
                        let decision_ns = now_ns().map_err(StartupError::Clock)?;
                        self.check_time(decision_ns, None)?;
                        self.sync_observed_profile(seconds(decision_ns), now_ns)?;
                    }
                    turn.startup_events.push(packet);
                }
                continue;
            }
            if kind != 0x52
                || turn.response_event_index.is_some()
                || Some((identity, opcode)) != pending.map(|p| (p.identity, p.opcode))
            {
                continue;
            }
            let accepted = self
                .link
                .as_mut()
                .unwrap()
                .broker
                .accept(identity, opcode, seconds(now))
                .map_err(|e| StartupError::Request(RequestError::Broker(e)))?;
            if !matches!(accepted, Acceptance::Accepted(_)) {
                return Err(StartupError::Invalid(
                    "eye startup request lost broker ownership",
                ));
            }
            self.pending = None;
            turn.response_event_index = Some(turn.startup_events.len());
            if matches!(opcode, frequency::QUERY | frequency::SET) {
                let next = self
                    .frequency
                    .reply(opcode, status, &packet.message.payload);
                // Parsing the largest advertisement walks 4094 mode pairs. Use
                // the submission time for the next request and its timeout.
                let submit_ns = now_ns().map_err(StartupError::Clock)?;
                self.check_time(submit_ns, None)?;
                self.send(next, seconds(submit_ns))?;
                continue;
            }
            if status != 0 {
                if opcode == SUBSCRIBE {
                    if self.image_subscription == Some(ImageSubscription::Negotiating) {
                        if !packet.message.payload.is_empty() {
                            return Err(StartupError::Invalid(
                                "unexpected subscription response data",
                            ));
                        }
                        self.image_subscription = Some(ImageSubscription::Rejected { status });
                        if status != PROTOCOL_UNAUTHORIZED {
                            self.link.as_mut().unwrap().image_startup_error =
                                Some(StartupError::Rejected {
                                    identity,
                                    opcode,
                                    status,
                                });
                        }
                        self.subscription_unconfirmed = false;
                        self.established = true;
                        continue;
                    }
                    self.subscription_unconfirmed = false;
                }
                if matches!(
                    opcode,
                    CALIBRATION_START | CALIBRATION_STOP | CALIBRATION_APPLY
                ) {
                    let inactive_stop =
                        opcode == CALIBRATION_STOP && status == PROTOCOL_STATE_ERROR;
                    if (opcode == CALIBRATION_APPLY || inactive_stop)
                        && !packet.message.payload.is_empty()
                    {
                        return Err(StartupError::Invalid(
                            "Unexpected startup calibration acknowledgment data",
                        ));
                    }
                    // The Windows Stop handler distinguishes calibration not started
                    // from a generic refusal which may leave the previous Start active.
                    self.profile.status.write_pending =
                        opcode == CALIBRATION_STOP && !inactive_stop;
                    self.profile.status.outcome = if inactive_stop {
                        self.profile.status.device_calibration_active = Some(false);
                        "stop_reported_inactive"
                    } else {
                        "rejected"
                    };
                    self.profile.status.rejection_status = Some(status);
                    if opcode == CALIBRATION_APPLY || inactive_stop {
                        // The Windows on_connected caller proceeds to the next settings.
                        self.begin_frequency_sync(seconds(now), now_ns)?;
                        continue;
                    }
                }
                return Err(StartupError::Rejected {
                    identity,
                    opcode,
                    status,
                });
            }
            self.advance(
                opcode,
                &packet.message.payload,
                seconds(now),
                &mut turn,
                now_ns,
            )?;
        }
        turn.established = self.established;
        Ok(turn)
    }

    fn advance(
        &mut self,
        opcode: u32,
        body: &[u8],
        now: f64,
        turn: &mut StartupTurn,
        clock: &mut impl FnMut() -> crate::Result<u64>,
    ) -> Result<(), StartupError> {
        let next = match opcode {
            PROTOCOL => {
                let raw = control::decode_reply(PROTOCOL, 2, body).map_err(StartupError::Codec)?;
                self.version = Some(u32::from_le_bytes(
                    raw.try_into().expect("version codec returns one word"),
                ));
                ACCESS_STATE
            }
            ACCESS_STATE => {
                let raw =
                    control::decode_reply(ACCESS_STATE, 2, body).map_err(StartupError::Codec)?;
                let state = std::array::from_fn(|i| {
                    u32::from_le_bytes(raw[4 * i..4 * i + 4].try_into().unwrap())
                });
                self.access = Some(state);
                let [enabled, feature_id, access] = state;
                if enabled != 0 && access == 0 {
                    return Err(StartupError::AccessRequired { feature_id });
                }
                let metadata = StartupMetadata::new(
                    self.version.unwrap(),
                    self.config.expected_serial.as_deref(),
                    self.config.discover_streams,
                )
                .map_err(StartupError::Metadata)?;
                let first = metadata.next_opcode().unwrap();
                self.metadata = Some(metadata);
                first
            }
            SUBSCRIBE => {
                if !body.is_empty() {
                    return Err(StartupError::Invalid(
                        "unexpected subscription response data",
                    ));
                }
                self.subscription_unconfirmed = false;
                let streams = &mut self.link.as_mut().unwrap().streams;
                if self.image_subscription == Some(ImageSubscription::Negotiating) {
                    streams.push(LIMITED_IMAGE);
                    self.image_subscription = Some(ImageSubscription::Active);
                } else {
                    streams.push(WEARABLE);
                    if self.image_subscription == Some(ImageSubscription::Requested) {
                        let submit_ns = clock().map_err(StartupError::Clock)?;
                        if submit_ns < self.config.deadline_ns {
                            self.image_subscription = Some(ImageSubscription::Negotiating);
                            return self.send(SUBSCRIBE, seconds(submit_ns));
                        }
                        self.finish_pending_subscription_only();
                    }
                }
                self.established = true;
                return Ok(());
            }
            CALIBRATION_START | CALIBRATION_STOP | CALIBRATION_APPLY => {
                if !body.is_empty() {
                    return Err(StartupError::Invalid(
                        "Unexpected startup calibration acknowledgment data",
                    ));
                }
                if opcode == CALIBRATION_START {
                    CALIBRATION_STOP
                } else {
                    self.profile.status.write_pending = false;
                    self.profile.status.outcome = if opcode == CALIBRATION_APPLY {
                        "applied"
                    } else {
                        "cleared"
                    };
                    return self.begin_frequency_sync(now, clock);
                }
            }
            _ => {
                let metadata = self.metadata.as_mut().unwrap();
                let update = metadata
                    .accept(opcode, body)
                    .map_err(StartupError::Metadata)?;
                match &update {
                    MetadataUpdate::Unit(unit) => self.serial = Some(unit.serial.clone()),
                    MetadataUpdate::StreamTypes(streams)
                        if self.image_subscription == Some(ImageSubscription::Requested)
                            && !streams.iter().any(|s| s.wire_id == LIMITED_IMAGE) =>
                    {
                        self.image_subscription = Some(ImageSubscription::Unavailable);
                    }
                    MetadataUpdate::State(state) if state.calibration_active.is_some() => {
                        self.profile.status.device_calibration_active = state.calibration_active
                    }
                    _ => (),
                }
                turn.metadata = Some(update);
                if let Some(next) = metadata.next_opcode() {
                    next
                } else if matches!(self.profile.policy, CalibrationPolicy::Off) {
                    return self.begin_frequency_sync(now, clock);
                } else {
                    return self.begin_profile_sync(clock);
                }
            }
        };
        self.send(next, now)
    }

    fn begin_profile_sync(
        &mut self,
        clock: &mut impl FnMut() -> crate::Result<u64>,
    ) -> Result<(), StartupError> {
        self.profile.load(self.serial.as_deref())?;
        // A bounded read is still file I/O. Recheck the actual time before submission.
        let now_ns = clock().map_err(StartupError::Clock)?;
        self.check_time(now_ns, None)?;
        let now = seconds(now_ns);
        if matches!(self.profile.policy, CalibrationPolicy::SavedProfile(_))
            && self.profile.local_id() == 0
        {
            self.profile.status.outcome = "preserved_device";
            return self.begin_frequency_sync(now, clock);
        }
        self.profile.wait_deadline = Some(now + self.config.request_timeout);
        self.sync_observed_profile(now, clock)
    }

    fn sync_observed_profile(
        &mut self,
        now: f64,
        clock: &mut impl FnMut() -> crate::Result<u64>,
    ) -> Result<(), StartupError> {
        let Some(device_id) = self.profile.status.device_profile_id else {
            return Ok(());
        };
        self.profile.wait_deadline = None;
        self.profile.status.startup_profile_generation =
            Some(self.profile.status.profile_generation);
        let action = profile::startup_action(device_id, self.profile.local_id());
        if action == StartupAction::Unchanged {
            self.profile.status.outcome = "unchanged";
            return self.begin_frequency_sync(now, clock);
        }
        if self.profile.status.device_calibration_active == Some(true) {
            return Err(StartupError::Invalid(
                "Tracker reports active calibration during startup profile synchronization",
            ));
        }
        self.profile.status.write_pending = true;
        let (opcode, outcome) = match action {
            StartupAction::Apply => (CALIBRATION_APPLY, "apply_pending"),
            StartupAction::StartStop => (CALIBRATION_START, "start_stop_pending"),
            StartupAction::Unchanged => unreachable!(),
        };
        self.profile.status.outcome = outcome;
        self.send(opcode, now)
    }

    fn begin_frequency_sync(
        &mut self,
        now: f64,
        clock: &mut impl FnMut() -> crate::Result<u64>,
    ) -> Result<(), StartupError> {
        let Some(directory) = self.frequency.directory.take() else {
            return self.send(SUBSCRIBE, now);
        };
        let serial = self
            .serial
            .as_deref()
            .ok_or(StartupError::Invalid("missing eye unit serial"))?;
        let next = self.frequency.load(&directory, serial);
        // The device request starts after the bounded settings read completes.
        let now_ns = clock().map_err(StartupError::Clock)?;
        self.check_time(now_ns, None)?;
        self.send(next, seconds(now_ns))
    }

    fn can_close_before_streaming(&self) -> bool {
        !self.established
            && self
                .link
                .as_ref()
                .is_some_and(|link| link.streams.is_empty())
            && !self.subscription_unconfirmed
            && !self.profile.status.write_pending
            && !self.frequency.status.write_unconfirmed
    }

    /// Close the already-open channel while only read requests remain. An
    /// uncertain write or active subscription needs its own resolution.
    pub(crate) fn close_before_streaming(&mut self, deadline_ns: u64) -> Result<(), StartupError> {
        if !self.can_close_before_streaming() {
            return Err(StartupError::Invalid(
                "cannot close eye channel with active or unconfirmed writes",
            ));
        }
        let link = self
            .link
            .as_mut()
            .ok_or(StartupError::Invalid("eye startup transport is closed"))?;
        let Mode::Platform(channel) = link.framer.mode() else {
            return Err(StartupError::Invalid("eye startup has no platform channel"));
        };
        let result = link.transport.close_channel(channel, seconds(deadline_ns));
        self.abort();
        result.map_err(StartupError::Usb)
    }

    pub fn into_established(mut self) -> Result<Established<T>, StartupError> {
        if !self.established {
            return Err(StartupError::Invalid(
                "wearable subscription has not been acknowledged",
            ));
        }
        let mut link = self.link.take().unwrap();
        link.frequency_write_unconfirmed = self.frequency.status.write_unconfirmed;
        link.reported_frequency = self.reported_frequency;
        Ok(link)
    }

    fn abort(&mut self) {
        self.established = false;
        self.pending = None;
        self.reported_frequency.hz = None;
        if let Some(mut link) = self.link.take() {
            let _ = link.broker.disconnect();
            link.transport.close();
        }
    }
}

impl<T: SessionTransport> Drop for WearableStartup<T> {
    fn drop(&mut self) {
        self.abort();
    }
}

#[cfg(test)]
pub(crate) mod tests;
