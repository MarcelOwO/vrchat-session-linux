use crate::{Error, Result};
use serde::Serialize;
use sranipal_core::{
    lip::{LipPostprocessor, Version},
    model::{Kind, Model, MAX_GRAPH_BYTES, MAX_PARAMETER_BYTES},
};
use sranipal_v4l2::{sys::Kernel, Device, Frame};
use std::{
    path::Path,
    time::{Duration, Instant},
};
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Versions {
    V1,
    V2,
    Both,
}
impl Versions {
    pub fn names(self) -> &'static [&'static str] {
        match self {
            Self::V1 => &["lip-v1"],
            Self::V2 => &["lip"],
            Self::Both => &["lip", "lip-v1"],
        }
    }
}
pub trait Predictor {
    fn predict(&mut self, image: &[u8]) -> Result<[f32; 30]>;
}
impl Predictor for Model {
    fn predict(&mut self, image: &[u8]) -> Result<[f32; 30]> {
        self.image(image)?
            .try_into()
            .map_err(|_| Error::Invalid("lip model returned the wrong output size"))
    }
}
pub struct Processor<P: Predictor> {
    pub predictor: P,
    pub versions: Versions,
    legacy: Option<LipPostprocessor>,
    modern: Option<LipPostprocessor>,
}
#[derive(Debug)]
pub struct Batch {
    pub sequence: i32,
    pub timestamp: i32,
    pub legacy: Option<[f32; 27]>,
    pub modern: Option<[f32; 60]>,
    pub pixels: Vec<u8>,
    pub raw: [f32; 30],
    pub expressions_active: bool,
}
impl Batch {
    pub fn payload(&self, legacy: bool, preview: bool) -> Result<Vec<u8>> {
        let weights: &[f32] = if legacy {
            self.legacy
                .as_ref()
                .ok_or(Error::Invalid("legacy output not present"))?
        } else {
            self.modern
                .as_ref()
                .ok_or(Error::Invalid("modern output not present"))?
        };
        if weights.iter().any(|x| !x.is_finite()) || self.pixels.len() != 320000 {
            return Err(Error::Invalid("invalid facial publication"));
        }
        let mut raw = Vec::with_capacity(8 + weights.len() * 4 + if preview { 320000 } else { 0 });
        raw.extend(self.sequence.to_le_bytes());
        raw.extend(self.timestamp.to_le_bytes());
        for w in weights {
            raw.extend(w.to_le_bytes());
        }
        if preview {
            raw.extend(&self.pixels);
        }
        Ok(raw)
    }
}
impl Processor<Model> {
    pub fn load(assets: &Path, versions: Versions) -> Result<Self> {
        let root = assets.join("model/LPrediction");
        let graph = crate::read_bounded(&root.join("lip_opencl.json"), MAX_GRAPH_BYTES)?;
        let parameters = crate::read_bounded(&root.join("lip_opencl.params"), MAX_PARAMETER_BYTES)?;
        Ok(Self::new(
            Model::load(Kind::Lip, &graph, &parameters)?,
            versions,
        ))
    }
}
impl<P: Predictor> Processor<P> {
    pub fn new(predictor: P, versions: Versions) -> Self {
        Self {
            predictor,
            versions,
            legacy: if versions != Versions::V2 {
                Some(LipPostprocessor::new(Version::V1))
            } else {
                None
            },
            modern: if versions != Versions::V1 {
                Some(LipPostprocessor::new(Version::V2))
            } else {
                None
            },
        }
    }
    pub fn process(
        &mut self,
        mut pixels: Vec<u8>,
        swap: bool,
        sequence: i32,
        timestamp: i32,
    ) -> Result<Batch> {
        if pixels.len() != 320000 {
            return Err(Error::Invalid("expected 320000 camera bytes"));
        }
        if swap {
            for row in pixels.as_chunks_mut::<800>().0 {
                row.rotate_left(400);
            }
        }
        let raw = self.predictor.predict(&pixels)?;
        if raw.iter().any(|v| !v.is_finite() || *v < 0.) {
            return Err(Error::Invalid("invalid lip model output"));
        }
        // A malformed output must not commit either version's numerical state.
        let mut legacy = self.legacy.clone();
        let mut modern = self.modern.clone();
        let v1 = if let Some(p) = &mut legacy {
            p.step(&raw)
                .map_err(|_| Error::Invalid("invalid model output"))?;
            Some(p.storage()[..27].try_into().unwrap())
        } else {
            None
        };
        let v2 = if let Some(p) = &mut modern {
            p.step(&raw)
                .map_err(|_| Error::Invalid("invalid model output"))?;
            Some(p.storage()[..60].try_into().unwrap())
        } else {
            None
        };
        if v1
            .as_ref()
            .is_some_and(|a: &[f32; 27]| a.iter().any(|v| !v.is_finite()))
            || v2
                .as_ref()
                .is_some_and(|a: &[f32; 60]| a.iter().any(|v| !v.is_finite()))
        {
            return Err(Error::Invalid("nonfinite lip weights"));
        }
        let expressions_active = modern
            .as_ref()
            .or(legacy.as_ref())
            .is_some_and(|p| p.expressions_active());
        self.legacy = legacy;
        self.modern = modern;
        Ok(Batch {
            sequence,
            timestamp,
            legacy: v1,
            modern: v2,
            pixels,
            raw,
            expressions_active,
        })
    }
}
impl<T: Source + ?Sized> Source for Box<T> {
    fn read(&mut self) -> Result<Option<Frame>> {
        (**self).read()
    }
    fn close(&mut self) -> Result<()> {
        (**self).close()
    }
    fn info(&self) -> serde_json::Value {
        (**self).info()
    }
}
pub trait Source {
    fn read(&mut self) -> Result<Option<Frame>>;
    fn close(&mut self) -> Result<()>;
    fn info(&self) -> serde_json::Value {
        serde_json::Value::Null
    }
}
pub struct Camera<K: Kernel> {
    pub device: Device<K>,
    pub timeout: Duration,
    pub deadline: Option<Instant>,
    pub stop_requested: fn() -> bool,
}

/// Keep one logical frame timeout while observing the CLI's deadline and
/// signals between short, non-destructive polls on the same capture buffers.
fn read_camera<T>(
    timeout: Duration,
    deadline: Option<Instant>,
    mut now: impl FnMut() -> Instant,
    stop: impl Fn() -> bool,
    mut read: impl FnMut(Duration) -> sranipal_v4l2::Result<T>,
) -> Result<Option<T>> {
    let until = now() + timeout;
    loop {
        let current = now();
        if stop() || deadline.is_some_and(|end| current >= end) {
            return Ok(None);
        }
        if current >= until {
            return Err(sranipal_v4l2::Error {
                kind: sranipal_v4l2::Kind::Timeout,
                errno: 0,
            }
            .into());
        }
        let end = deadline.map_or(until, |end| end.min(until));
        let wait = (end - current).min(Duration::from_millis(200));
        match read(wait) {
            Err(e) if e.kind == sranipal_v4l2::Kind::Timeout => continue,
            result => return Ok(Some(result?)),
        }
    }
}
impl<K: Kernel> Source for Camera<K> {
    fn read(&mut self) -> Result<Option<Frame>> {
        read_camera(
            self.timeout,
            self.deadline,
            Instant::now,
            self.stop_requested,
            |wait| self.device.read(wait.as_secs_f64()),
        )
    }
    fn close(&mut self) -> Result<()> {
        Ok(self.device.close()?)
    }
    fn info(&self) -> serde_json::Value {
        let s = &self.device.stats;
        let control = &self.device.sensor_status;
        serde_json::json!({
            "damaged_frames": s.damaged, "short_frames": s.short, "missing_driver_frames": s.missing,
            "superseded_frames": s.superseded, "driver_sequence_discontinuities": s.discontinuities,
            "driver_frame_age_ms": s.age_ms, "sensor_registers_written": control.registers_done,
            "sensor_queries": control.queries,
            "stream_start_exchange": control.start.as_ref().map(|exchange| serde_json::json!({
                "last_marker": exchange.last_marker,
                "completion_marker_seen": exchange.last_marker == 0x56,
                "write_calls": exchange.writes, "read_calls": exchange.reads
            }))
        })
    }
}
pub trait Sink {
    fn publish(&mut self, batch: &Batch, now_ns: u64) -> Result<()>;
    fn invalidate(&mut self) -> Result<()>;
    fn close(&mut self) -> Result<()>;
}
pub trait Clock {
    fn now_ns(&mut self) -> Result<u64>;
}
pub struct SystemClock;
impl Clock for SystemClock {
    fn now_ns(&mut self) -> Result<u64> {
        crate::monotonic_ns()
    }
}
#[derive(Clone, Copy, Debug)]
pub enum Timestamp {
    Host,
    Device,
    Explicit(i32),
}
#[derive(Debug, Serialize, Default)]
pub struct Metrics {
    pub frames_published: u64,
    pub frame_wait_timeouts: u64,
    pub consecutive_wait_timeouts: u64,
    pub processing_samples: u64,
    pub processing_total_ns: u64,
    pub capture_to_output_samples: u64,
    pub capture_to_output_total_ns: u64,
    pub captures_over_frame_interval: u64,
    pub pixel_changes: u64,
    pub presence_samples: u64,
    pub presence_above_threshold: u64,
    pub expression_gate_frames: u64,
    pub last_sdk_stamp_ns: Option<u64>,
    pub last_frame_monotonic_ns: Option<u64>,
    pub last_capture_ns: Option<u64>,
    pub capture_interval_ns: Option<u64>,
    pub camera_reported_fps: Option<f64>,
    pub source_frame_counter: u32,
    pub failure_stage: Option<&'static str>,
    pub closed: bool,
}
#[derive(Debug, PartialEq, Eq)]
pub enum Step {
    Published,
    Timeout,
    End,
}
pub struct Runtime<S: Source, P: Predictor, W: Sink, C: Clock> {
    pub source: S,
    pub processor: Processor<P>,
    pub sink: W,
    pub clock: C,
    pub swap: bool,
    pub timestamp: Timestamp,
    pub metrics: Metrics,
    previous: Option<Vec<u8>>,
    failed: bool,
}
impl<S: Source, P: Predictor, W: Sink, C: Clock> Runtime<S, P, W, C> {
    pub fn new(
        source: S,
        processor: Processor<P>,
        sink: W,
        clock: C,
        swap: bool,
        timestamp: Timestamp,
    ) -> Self {
        Self {
            source,
            processor,
            sink,
            clock,
            swap,
            timestamp,
            metrics: Metrics::default(),
            previous: None,
            failed: false,
        }
    }
    pub fn step(&mut self) -> Result<Step> {
        if self.failed || self.metrics.closed {
            return Err(Error::Closed);
        }
        self.metrics.failure_stage = Some("capture");
        match self.step_inner() {
            Ok(step) => {
                self.metrics.failure_stage = None;
                Ok(step)
            }
            Err(Error::Camera(e))
                if self.metrics.failure_stage == Some("capture")
                    && e.kind == sranipal_v4l2::Kind::Timeout =>
            {
                self.metrics.frame_wait_timeouts += 1;
                self.metrics.consecutive_wait_timeouts += 1;
                self.metrics.failure_stage = None;
                Ok(Step::Timeout)
            }
            Err(e) => {
                self.failed = true;
                self.metrics.last_sdk_stamp_ns = None;
                let _ = self.source.close();
                let _ = self.sink.invalidate();
                Err(e)
            }
        }
    }
    fn step_inner(&mut self) -> Result<Step> {
        let Some(frame) = self.source.read()? else {
            return Ok(Step::End);
        };
        self.metrics.consecutive_wait_timeouts = 0;
        self.metrics.capture_interval_ns = self
            .metrics
            .last_capture_ns
            .and_then(|last| frame.host_ns.checked_sub(last));
        self.metrics.last_capture_ns = Some(frame.host_ns);
        self.metrics.failure_stage = Some("processing");
        let timestamp = match self.timestamp {
            Timestamp::Explicit(t) => t,
            Timestamp::Host => (frame.host_ns / 1_000_000) as u32 as i32,
            Timestamp::Device => {
                (frame
                    .device_ns
                    .ok_or(Error::Invalid("no driver monotonic timestamp"))?
                    / 1_000_000) as u32 as i32
            }
        };
        self.metrics.source_frame_counter = self.metrics.source_frame_counter.wrapping_add(1);
        let start = self.clock.now_ns()?;
        let batch = self.processor.process(
            frame.pixels,
            self.swap,
            self.metrics.source_frame_counter as i32,
            timestamp,
        )?;
        let end = self.clock.now_ns()?;
        self.metrics.processing_total_ns = self
            .metrics
            .processing_total_ns
            .saturating_add(end.saturating_sub(start));
        self.metrics.processing_samples += 1;
        self.metrics.failure_stage = Some("publication");
        self.sink.publish(&batch, end)?;
        let published = self.clock.now_ns()?;
        if let Some(elapsed) = published.checked_sub(frame.host_ns) {
            self.metrics.capture_to_output_samples += 1;
            self.metrics.capture_to_output_total_ns = self
                .metrics
                .capture_to_output_total_ns
                .saturating_add(elapsed);
            if self
                .metrics
                .camera_reported_fps
                .is_some_and(|fps| elapsed as f64 * fps > 1e9)
            {
                self.metrics.captures_over_frame_interval += 1;
            }
        }
        // Packing is fixed for the lifetime of a capture generation. Keep the
        // previous packed buffer by moving it after publication.
        let changed = self
            .previous
            .as_ref()
            .is_some_and(|previous| previous != &batch.pixels);
        self.previous = Some(batch.pixels);
        self.metrics.pixel_changes += u64::from(changed);
        self.metrics.presence_samples += 1;
        self.metrics.presence_above_threshold += u64::from(f64::from(batch.raw[0]) >= 0.4);
        self.metrics.expression_gate_frames += u64::from(batch.expressions_active);
        self.metrics.frames_published += 1;
        self.metrics.last_frame_monotonic_ns = Some(published);
        self.metrics.last_sdk_stamp_ns = Some(end);
        Ok(Step::Published)
    }
    /// Reopen only the capture generation, retaining model and both histories.
    /// Caller selects the same identity and decides whether an error is retryable.
    pub fn reopen_with<F>(&mut self, open: F) -> Result<()>
    where
        F: FnOnce() -> Result<(S, bool, Option<f64>)>,
    {
        if self.metrics.closed {
            return Err(Error::Closed);
        }
        self.failed = true;
        self.metrics.failure_stage = Some("capture");
        self.metrics.last_frame_monotonic_ns = None;
        self.metrics.last_sdk_stamp_ns = None;
        let cleanup = self.source.close();
        let invalidation = self.sink.invalidate();
        cleanup?;
        invalidation?;
        // Open only after the old generation has released its descriptor.
        let (source, swap, fps) = open()?;
        self.source = source;
        self.swap = swap;
        self.metrics.source_frame_counter = 0;
        self.metrics.consecutive_wait_timeouts = 0;
        self.metrics.last_capture_ns = None;
        self.metrics.capture_interval_ns = None;
        self.metrics.camera_reported_fps = fps;
        self.previous = None;
        self.failed = false;
        self.metrics.failure_stage = None;
        Ok(())
    }
    pub fn close(&mut self) -> Result<()> {
        if self.metrics.closed {
            return Ok(());
        }
        self.metrics.closed = true;
        self.previous = None;
        let source = self.source.close();
        let sink = self.sink.close();
        source?;
        sink
    }
}
impl<S: Source, P: Predictor, W: Sink, C: Clock> Drop for Runtime<S, P, W, C> {
    fn drop(&mut self) {
        let _ = self.close();
    }
}
#[cfg(test)]
mod tests;
