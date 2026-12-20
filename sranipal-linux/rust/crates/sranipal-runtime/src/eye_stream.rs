//! Process bulk input from an established eye session. The session owner supplies
//! the selected channel, active streams and completed clock samples. Control
//! replies and notifications remain available to the session owner.
pub mod driver;
pub mod gaze;
mod pipeline;
pub use pipeline::EyeFramePipeline;
pub(crate) use pipeline::LiveEyeModel;

use crate::{
    eye_events::{
        ArrivalLimit, Associated, Association, EventStats, EyeEvents, WearableConvergence,
    },
    eye_processing::{self, EyeBypass, EyeOutput, EyeProcessor},
    publication::EyePublisher,
    Error, Result,
};
use sranipal_core::{
    control,
    eye_clock::{gate, Gate},
    time_sync::{Estimator, Sample},
    wire::{Framer, Mode, Packet},
};
use std::path::Path;

const EYE_STREAMS: [u32; 4] = [0x505, 0x508, 0x509, 0x50b];
use gaze::{CameraGaze, DEFAULT_SENSITIVITY};

/// Rate last reported by this platform connection, independent of any requested
/// rate. A malformed notification leaves a previous valid observation intact.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct ReportedFrequency {
    pub hz: Option<f32>,
    pub rejected: u64,
}

impl ReportedFrequency {
    pub(crate) fn observe(&mut self, packet: &Packet) {
        let [kind, _, _, opcode, status] = packet.message.words;
        if kind != 0x4e || !matches!(opcode, 1640 | 1680) {
            return;
        }
        if status == 0 {
            if let Ok(bytes) = control::decode_reply(opcode, 0, &packet.message.payload) {
                let bits = bytes
                    .try_into()
                    .expect("frequency notification codec returns one float");
                self.hz = Some(f32::from_le_bytes(bits));
                return;
            }
        }
        self.rejected += 1;
    }
}

#[derive(Clone, Copy, Debug)]
pub struct StreamConfig {
    pub mode: Mode,
    pub association: Association,
    pub allow_partial: bool,
    pub arrival_limit: Option<ArrivalLimit>,
    /// Maximum age of the estimator's selected sample, in seconds.
    pub max_clock_age: Option<f64>,
    pub bypass: EyeBypass,
}

#[derive(Debug, Default)]
pub struct StreamStats {
    pub streaming_wearable_events: u64,
    pub streaming_image_events: u64,
    pub unsynchronized_measurements: u64,
    pub clock_age_dropped_measurements: u64,
    pub frames_published: u64,
    pub image_model_runs: u64,
    pub image_cache_hits: u64,
}

/// The established session owns the meaning of a control reply. A close
/// suppresses all tracking events from the same read, even preceding ones.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Dispatch {
    Continue,
    Close,
}

#[derive(Debug, Default)]
pub struct StreamBatch {
    /// Unconsumed packets retain their envelope direction, inner header and
    /// payload, in arrival order. The live session owns all request matching.
    pub controls: Vec<Packet>,
    pub sequences: Vec<i32>,
    /// The control dispatcher observed the session closing in this batch.
    pub closed: bool,
}

pub struct EyeStream {
    pipeline: EyeFramePipeline,
    input: Connection,
}

struct Connection {
    framer: Framer,
    /// Successful subscription order from the session owner. Recorded input
    /// may accept every known stream without owning a device subscription.
    subscriptions: Option<Vec<u32>>,
    clock: Estimator,
    max_clock_age: Option<f64>,
    events: EyeEvents,
    gaze: CameraGaze,
    output: EyePublisher,
    stats: StreamStats,
    reported_frequency: ReportedFrequency,
    closed: bool,
}

impl EyeStream {
    /// Accept all recognized eye stream opcodes (e.g. for recorded input).
    pub fn open(config: StreamConfig, frame_dir: &Path, assets: Option<&Path>) -> Result<Self> {
        let mut stream = Self::open_subscribed(config, frame_dir, assets, &EYE_STREAMS)?;
        stream.input.subscriptions = None;
        Ok(stream)
    }

    /// Use the eye stream opcodes actually established by the session.
    pub fn open_subscribed(
        config: StreamConfig,
        frame_dir: &Path,
        assets: Option<&Path>,
        active: &[u32],
    ) -> Result<Self> {
        let framer = Framer::new(config.mode).map_err(|_| Error::Invalid("invalid eye channel"))?;
        Self::from_established(
            config,
            frame_dir,
            assets,
            active,
            framer,
            Estimator::default(),
        )
    }

    /// Transfer the established channel's partially assembled input and
    /// selected clock sample without resetting either. Complete packets
    /// already yielded by that channel can be submitted with
    /// `feed_packets_with_clock` before the next bulk transfer.
    pub fn from_established(
        config: StreamConfig,
        frame_dir: &Path,
        assets: Option<&Path>,
        active: &[u32],
        framer: Framer,
        clock: Estimator,
    ) -> Result<Self> {
        Self::from_established_with_output(
            config,
            || EyePublisher::new(frame_dir),
            assets,
            active,
            framer,
            clock,
        )
    }

    /// Attach a USB session to its SDK output. A host which reserves the
    /// frame writer before negotiation can transfer that lease here.
    pub fn from_established_with_output(
        config: StreamConfig,
        output: impl FnOnce() -> Result<EyePublisher>,
        assets: Option<&Path>,
        active: &[u32],
        framer: Framer,
        clock: Estimator,
    ) -> Result<Self> {
        let pipeline = EyeFramePipeline::load(config.association, assets, config.bypass)?;
        Self::with_camera(
            config,
            output,
            pipeline,
            active,
            framer,
            clock,
            DEFAULT_SENSITIVITY,
        )
    }

    pub(crate) fn with_camera(
        config: StreamConfig,
        output: impl FnOnce() -> Result<EyePublisher>,
        pipeline: EyeFramePipeline,
        active: &[u32],
        framer: Framer,
        clock: Estimator,
        factor: f64,
    ) -> Result<Self> {
        let input = Connection::new(config, output, active, framer, clock, factor)?;
        Ok(Self { pipeline, input })
    }

    /// Reattach only after the caller has re-established the original unit's
    /// identity. The connection must be closed. A failed reattach retains the
    /// original prediction histories for another attempt.
    pub fn reconnect(
        &mut self,
        config: StreamConfig,
        frame_dir: &Path,
        active: &[u32],
        framer: Framer,
        clock: Estimator,
    ) -> Result<()> {
        if !self.input.closed {
            return Err(Error::Invalid("eye connection is still active"));
        }
        if config.association != self.pipeline.association
            || config.bypass.legacy != self.pipeline.bypass.legacy
            || config.bypass.v2 != self.pipeline.bypass.v2
        {
            return Err(Error::Invalid(
                "eye predictor configuration changed during reconnect",
            ));
        }
        let input = Connection::new(
            config,
            || EyePublisher::new(frame_dir),
            active,
            framer,
            clock,
            self.input.gaze.factor,
        )?;
        self.input = input;
        Ok(())
    }

    pub fn stats(&self) -> &StreamStats {
        &self.input.stats
    }

    /// Preserve observations collected by the owner of the negotiated channel.
    pub fn with_startup_frequency(mut self, observed: ReportedFrequency) -> Self {
        self.input.reported_frequency = observed;
        self
    }

    pub fn reported_frequency(&self) -> ReportedFrequency {
        self.input.reported_frequency
    }

    /// Latest admitted wearable callback; independent of image association.
    pub fn wearable_convergence(&self) -> Option<WearableConvergence> {
        self.input.events.wearable_convergence()
    }

    pub fn event_stats(&self) -> &EventStats {
        self.input.events.stats()
    }

    pub fn offset_us(&self) -> Option<i64> {
        self.input.clock.offset()
    }

    pub fn gaze_sensitivity(&self) -> Result<f64> {
        if self.input.closed {
            return Err(Error::Closed);
        }
        Ok(self.input.gaze.factor)
    }

    /// A new camera retains the host setting and starts with filtering disabled.
    /// Writing a factor below one enables filtering and resets the 18 histories.
    pub fn set_gaze_sensitivity(&mut self, value: f64) -> Result<()> {
        if self.input.closed {
            return Err(Error::Closed);
        }
        self.input.gaze.set(value)
    }

    pub fn is_user_calibration_needed(&self) -> Result<bool> {
        self.input.events.is_user_calibration_needed()
    }

    pub fn latest_foveated_record(&self) -> Option<&[u8; 52]> {
        self.input.events.latest_foveated_record()
    }

    /// All three timestamps use microseconds. A completed slow exchange retains
    /// the previous offset and returns false, as in the SDK time-sync service.
    pub fn update_clock(&mut self, sample: Sample) -> Result<bool> {
        if self.input.closed {
            return Err(Error::Closed);
        }
        match self.input.clock.update(sample) {
            Ok(accepted) => Ok(accepted),
            Err(_) => {
                self.close()?;
                Err(Error::Invalid("invalid eye clock sample"))
            }
        }
    }

    pub fn feed(&mut self, bytes: &[u8], now_ns: u64) -> Result<StreamBatch> {
        self.feed_with_clock(bytes, || Ok(now_ns))
    }

    /// Use the same monotonic clock as the USB exchange. Sample it before
    /// applying the optional age limit and again after processing each frame.
    pub fn feed_with_clock(
        &mut self,
        bytes: &[u8],
        now_ns: impl FnMut() -> Result<u64>,
    ) -> Result<StreamBatch> {
        let packets = self.frame_input(bytes)?;
        self.feed_packets_with_clock(packets, now_ns)
    }

    /// Dispatch all control replies and notifications in wire order before
    /// advancing any tracking state for this read. The session can reject a
    /// reply or acknowledge closure without briefly publishing stale gaze.
    pub fn feed_with_dispatch(
        &mut self,
        bytes: &[u8],
        now_ns: impl FnMut() -> Result<u64>,
        dispatch: impl FnMut(&Packet) -> Result<Dispatch>,
    ) -> Result<StreamBatch> {
        let packets = self.frame_input(bytes)?;
        self.feed_packets_with_dispatch(packets, now_ns, dispatch)
    }

    fn frame_input(&mut self, bytes: &[u8]) -> Result<Vec<Packet>> {
        if self.input.closed {
            return Err(Error::Closed);
        }
        match self.input.framer.feed(bytes) {
            Ok(packets) => Ok(packets),
            Err(_) => {
                self.close()?;
                Err(Error::Invalid("invalid eye stream framing"))
            }
        }
    }

    pub fn feed_packets_with_clock(
        &mut self,
        packets: impl IntoIterator<Item = Packet>,
        now_ns: impl FnMut() -> Result<u64>,
    ) -> Result<StreamBatch> {
        let mut controls = Vec::new();
        let mut batch = self.submit(packets, now_ns, |p, _clock| {
            controls.push(p);
            Ok(Dispatch::Continue)
        })?;
        batch.controls = controls;
        Ok(batch)
    }

    /// Apply live session dispatch to a preframed batch from the handoff.
    /// Dispatched control packets are never also returned in the batch.
    pub fn feed_packets_with_dispatch(
        &mut self,
        packets: impl IntoIterator<Item = Packet>,
        now_ns: impl FnMut() -> Result<u64>,
        mut dispatch: impl FnMut(&Packet) -> Result<Dispatch>,
    ) -> Result<StreamBatch> {
        self.submit(packets, now_ns, |p, _clock| dispatch(&p))
    }

    fn submit(
        &mut self,
        packets: impl IntoIterator<Item = Packet>,
        mut now_ns: impl FnMut() -> Result<u64>,
        mut dispatch: impl FnMut(Packet, &mut dyn FnMut() -> Result<u64>) -> Result<Dispatch>,
    ) -> Result<StreamBatch> {
        if self.input.closed {
            return Err(Error::Closed);
        }
        let mut packets: Vec<_> = packets.into_iter().collect();
        let result = (|| {
            // Extracting controls keeps the framer's vector storage for gaze
            // and images. On close/error we discard the rest without dispatch.
            let mode = self.input.framer.mode();
            let subscriptions = self.input.subscriptions.as_deref().unwrap_or(&EYE_STREAMS);
            for control in packets.extract_if(.., |p| {
                !on_channel(mode, p)
                    || p.message.words[0] != 0x53
                    || !subscriptions.contains(&p.message.words[3])
            }) {
                if on_channel(mode, &control) {
                    self.input.reported_frequency.observe(&control);
                }
                if dispatch(control, &mut now_ns)? == Dispatch::Close {
                    return Ok(StreamBatch {
                        closed: true,
                        ..StreamBatch::default()
                    });
                }
            }
            self.publish_events(packets, &mut now_ns)
        })();
        if !matches!(&result, Ok(batch) if !batch.closed) {
            self.close()?;
        }
        result
    }

    fn publish_events(
        &mut self,
        packets: Vec<Packet>,
        now_ns: &mut impl FnMut() -> Result<u64>,
    ) -> Result<StreamBatch> {
        let mut batch = StreamBatch::default();
        let mut staged = None;
        for packet in packets {
            let opcode = packet.message.words[3];
            let offset = self.input.clock.offset();
            match opcode {
                0x505 => {
                    self.input.stats.streaming_wearable_events += 1;
                    let selected = self.input.clock.selected().map(|s| s.sample.after);
                    let now_us = if self.input.max_clock_age.is_some() && selected.is_some() {
                        now_ns()? / 1_000
                    } else {
                        0
                    };
                    match gate(offset.is_some(), selected, now_us, self.input.max_clock_age)
                        .map_err(|_| Error::Invalid("invalid wearable clock age"))?
                    {
                        Gate::Unsynchronized => {
                            self.input.stats.unsynchronized_measurements += 1;
                            continue;
                        }
                        Gate::Stale => {
                            self.input.stats.clock_age_dropped_measurements += 1;
                            continue;
                        }
                        Gate::Allow => {}
                    }
                }
                0x508 | 0x50b => self.input.stats.streaming_image_events += 1,
                _ => {}
            }
            // Images and foveated notifications retain their own timestamps.
            // Only admitted wearables use the offset to project an SDK timestamp.
            if let Some(sample) = self.input.events.feed_message_with_clock(
                &packet.message,
                offset.unwrap_or(0),
                || now_ns().map(|ns| ns as f64 / 1e9),
            )? {
                if self.input.events.uses_htc_buffer() {
                    staged = Some(sample);
                } else {
                    self.publish_sample(sample, &mut batch, now_ns)?;
                }
            }
        }
        if let Some(mut sample) = staged {
            // The camera worker reads the buffers after all queued callbacks,
            // including any image callbacks following the last measurement.
            sample.pixels = Some(self.input.events.htc_pixels());
            self.publish_sample(sample, &mut batch, now_ns)?;
        }
        Ok(batch)
    }

    fn publish_sample(
        &mut self,
        mut sample: Associated,
        batch: &mut StreamBatch,
        now_ns: &mut impl FnMut() -> Result<u64>,
    ) -> Result<()> {
        let previous_runs = self.pipeline.model_runs();
        let previous_hits = self.pipeline.cache_hits();
        let frame =
            self.pipeline
                .process_with_gaze(&mut sample, &mut self.input.gaze, now_ns()?)?;
        self.input.stats.image_model_runs += self.pipeline.model_runs() - previous_runs;
        self.input.stats.image_cache_hits += self.pipeline.cache_hits() - previous_hits;
        self.input.output.publish(&frame, now_ns()?)?;
        self.input.stats.frames_published += 1;
        batch.sequences.push(sample.sequence);
        Ok(())
    }

    /// Normal end of input additionally checks for an incomplete service or USB
    /// packet. A disconnect/stop can discard an in-flight transfer with close().
    pub fn finish(&mut self) -> Result<()> {
        if self.input.closed {
            return Err(Error::Closed);
        }
        let framing = self.input.framer.finish();
        self.close()?;
        framing.map_err(|_| Error::Invalid("truncated eye stream input"))
    }

    pub fn close(&mut self) -> Result<()> {
        self.input.closed = true;
        self.input.reported_frequency.hz = None;
        self.input.framer.reset();
        self.input.events.close();
        self.input.clock.reset();
        self.input.output.close()
    }
}

fn on_channel(mode: Mode, packet: &Packet) -> bool {
    !matches!(mode, Mode::Platform(channel) if packet.direction & (1 << channel) == 0)
}

impl Connection {
    fn new(
        config: StreamConfig,
        output: impl FnOnce() -> Result<EyePublisher>,
        active: &[u32],
        framer: Framer,
        clock: Estimator,
        gaze_sensitivity: f64,
    ) -> Result<Self> {
        if framer.mode() != config.mode {
            return Err(Error::Invalid(
                "established eye framing profile or channel differs",
            ));
        }
        if active.is_empty() {
            return Err(Error::Invalid("no active eye streams"));
        }
        // The input filter accepts repeated IDs. Keep the first position of
        // each stream so teardown sends exactly one unsubscribe per stream.
        let mut subscriptions = Vec::with_capacity(active.len().min(EYE_STREAMS.len()));
        for opcode in active {
            if !EYE_STREAMS.contains(opcode) {
                return Err(Error::Invalid("unknown eye stream opcode"));
            }
            if !subscriptions.contains(opcode) {
                subscriptions.push(*opcode);
            }
        }
        gate(false, None, 0, config.max_clock_age)
            .map_err(|_| Error::Invalid("invalid wearable clock age"))?;
        Ok(Self {
            framer,
            subscriptions: Some(subscriptions),
            clock,
            max_clock_age: config.max_clock_age,
            gaze: CameraGaze::new(gaze_sensitivity)?,
            events: EyeEvents::with_arrival_limit(
                config.association,
                config.allow_partial,
                config.arrival_limit,
            )?,
            output: output()?,
            stats: StreamStats::default(),
            reported_frequency: ReportedFrequency::default(),
            closed: false,
        })
    }
}

#[cfg(test)]
mod tests;
