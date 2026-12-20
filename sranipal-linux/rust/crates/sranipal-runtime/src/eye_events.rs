//! Associate wearable measurements and limited-eye images. Live callers may
//! bound image and matching-ID retention by host arrival time.
use crate::{Error, Result};
use sranipal_core::{
    images::{Assembler, Image, Pair, Push, PIXELS},
    payload::{self, Field, Kind},
    tracking::{htc_timestamp_ms, Conversion},
    wire::Message,
};
use std::{collections::VecDeque, sync::Arc};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Association {
    HtcBuffer,
    LatestImage,
    MatchingFrameId,
    WearableOnly,
}

#[derive(Clone, Copy, Debug)]
pub enum ArrivalLimit {
    LatestImage(f64),
    MatchingFrameId(f64),
}

/// Tobii wearable callback observation (fields 28 and 29). The HTC SDK's
/// combined-eye projection leaves its own convergence fields untouched.
#[derive(Clone, Copy, Debug, PartialEq, serde::Serialize)]
pub struct WearableConvergence {
    pub valid: bool,
    pub value: f32,
    pub source_timestamp: u64,
}

#[derive(Debug, PartialEq)]
pub struct Associated {
    pub verbose: [u8; 200],
    pub sequence: i32,
    pub timestamp: i32,
    pupil_y: [Option<f32>; 2],
    pub convergence: Option<WearableConvergence>,
    /// Horizontally packed 100x200 image; absent in wearable-only mode.
    pub pixels: Option<Arc<[u8]>>,
}

#[derive(Default, Debug)]
pub struct EventStats {
    pub rejected_wearable_samples: u64,
    pub rejected_image_events: u64,
    pub stereo_pairs: u64,
    pub foveated_samples: u64,
    pub rejected_foveated_events: u64,
    pub mismatched_image_pairs: u64,
    pub expired_image_samples: u64,
    pub expired_match_samples: u64,
    pub expired_partial_images: u64,
}

/// Same insertion order and independent bounds as EyeRuntime's three
/// matching-frame-ID caches. Replacing a key makes it the newest entry.
const MAX_PENDING: usize = 16;
struct Timed<T> {
    value: T,
    arrivals: [Option<f64>; 2],
}

impl<T> Timed<T> {
    fn single(value: T, arrival: Option<f64>) -> Self {
        Self {
            value,
            arrivals: [arrival, None],
        }
    }

    fn stale(&self, now: f64, limit: f64) -> bool {
        self.arrivals
            .iter()
            .flatten()
            .any(|stamp| !(0.0..=limit).contains(&(now - stamp)))
    }
}

type Pending<T> = VecDeque<(u32, Timed<T>)>;

fn take<T>(cache: &mut Pending<T>, sequence: u32) -> Option<T> {
    let pos = cache.iter().position(|(id, _)| *id == sequence)?;
    cache.remove(pos).map(|(_, item)| item.value)
}

fn remember<T>(cache: &mut Pending<T>, sequence: u32, value: Timed<T>) {
    take(cache, sequence);
    if cache.len() == MAX_PENDING {
        cache.pop_front();
    }
    cache.push_back((sequence, value));
}

fn expire<T>(cache: &mut Pending<T>, now: f64, limit: f64) -> u64 {
    let before = cache.len();
    cache.retain(|(_, item)| !item.stale(now, limit));
    (before - cache.len()) as u64
}

pub struct EyeEvents {
    association: Association,
    allow_partial: bool,
    assembler: Assembler,
    latest: Option<Timed<Arc<[u8]>>>,
    images: Pending<Arc<[u8]>>,
    measurements: Pending<Associated>,
    completed: Pending<()>,
    latest_pupils: Option<[Option<f32>; 2]>,
    latest_convergence: Option<WearableConvergence>,
    latest_foveated: Option<[u8; 52]>,
    stats: EventStats,
    closed: bool,
}

impl EyeEvents {
    pub fn new(association: Association, allow_partial: bool) -> Self {
        Self {
            association,
            allow_partial,
            assembler: Assembler::default(),
            latest: None,
            images: Pending::new(),
            measurements: Pending::new(),
            completed: Pending::new(),
            latest_pupils: None,
            latest_convergence: None,
            latest_foveated: None,
            stats: EventStats::default(),
            closed: false,
        }
    }

    /// A limit is expressed in seconds, measured on a single host monotonic clock.
    pub fn with_arrival_limit(
        association: Association,
        allow_partial: bool,
        limit: Option<ArrivalLimit>,
    ) -> Result<Self> {
        let mut events = Self::new(association, allow_partial);
        if let Some(limit) = limit {
            let seconds = match (association, limit) {
                (Association::LatestImage, ArrivalLimit::LatestImage(s))
                | (Association::MatchingFrameId, ArrivalLimit::MatchingFrameId(s)) => s,
                _ => {
                    return Err(Error::Invalid(
                        "eye arrival limit does not match association",
                    ))
                }
            };
            events
                .assembler
                .configure(seconds)
                .map_err(|_| Error::Invalid("eye arrival limit must be positive and finite"))?;
        }
        Ok(events)
    }

    pub fn stats(&self) -> &EventStats {
        &self.stats
    }

    /// HTC tests the latest measured vertical pupil positions against strict
    /// binary32 bounds. One in-range eye is conclusive; outside that range,
    /// both source fields must have been supplied to report calibration needed.
    pub fn is_user_calibration_needed(&self) -> Result<bool> {
        if self.closed {
            return Err(Error::Closed);
        }
        let pupils = self
            .latest_pupils
            .ok_or(Error::Invalid("no eye measurement is available"))?;
        if pupils.iter().flatten().any(|&y| 0.35 < y && y < 0.65) {
            return Ok(false);
        }
        if pupils.iter().any(Option::is_none) {
            return Err(Error::Invalid(
                "pupil positions are incomplete; calibration status is unknown",
            ));
        }
        Ok(true)
    }

    pub fn wearable_convergence(&self) -> Option<WearableConvergence> {
        self.latest_convergence
    }

    pub fn latest_foveated_record(&self) -> Option<&[u8; 52]> {
        self.latest_foveated.as_ref()
    }

    pub fn close(&mut self) {
        self.closed = true;
        self.assembler.reset();
        self.latest = None;
        self.images.clear();
        self.measurements.clear();
        self.completed.clear();
        self.latest_pupils = None;
        self.latest_convergence = None;
        self.latest_foveated = None;
    }

    /// Feed exactly one inner service message. Malformed payloads in a framed
    /// event are counted and skipped, so later intact samples still replay.
    /// Framing errors and failed eye notifications end the replay.
    pub fn feed(&mut self, service_bytes: &[u8], offset_us: i64) -> Result<Option<Associated>> {
        if self.closed {
            return Err(Error::Closed);
        }
        let message = match Message::decode(service_bytes) {
            Ok(message) => message,
            Err(_) => {
                self.close();
                return Err(Error::Invalid("invalid eye service message"));
            }
        };
        self.feed_message(&message, offset_us)
    }

    pub fn feed_message(
        &mut self,
        message: &Message,
        offset_us: i64,
    ) -> Result<Option<Associated>> {
        self.feed_message_at(message, offset_us, None)
    }

    /// Host arrival time is independent of the device clock used in SDK frames.
    /// Recorded input without an age policy does not require a host timestamp.
    pub fn feed_message_at(
        &mut self,
        message: &Message,
        offset_us: i64,
        arrival_seconds: Option<f64>,
    ) -> Result<Option<Associated>> {
        self.feed_message_with_clock(message, offset_us, || {
            arrival_seconds.ok_or(Error::Invalid(
                "timed eye association requires host arrival time",
            ))
        })
    }

    /// Read the host clock when a decoded image enters the assembler, and
    /// again when matching a completed pair. Time spent processing the pair
    /// can exceed the configured age before the pair is consumed.
    pub fn feed_message_with_clock(
        &mut self,
        message: &Message,
        offset_us: i64,
        mut now: impl FnMut() -> Result<f64>,
    ) -> Result<Option<Associated>> {
        if self.closed {
            return Err(Error::Closed);
        }
        let result = self.consume(message, offset_us, &mut now);
        if result.is_err() {
            self.close();
        }
        result
    }

    fn consume(
        &mut self,
        msg: &Message,
        offset_us: i64,
        now: &mut impl FnMut() -> Result<f64>,
    ) -> Result<Option<Associated>> {
        let [kind, _, _, opcode, status] = msg.words;
        if kind != 0x53 || !matches!(opcode, 0x505 | 0x508 | 0x509 | 0x50b) {
            return Ok(None);
        }
        if status != 0 {
            return Err(Error::Invalid("unsuccessful unsolicited eye event"));
        }
        if opcode == 0x509 {
            let record = payload::decode(Kind::Foveated, &msg.payload)
                .and_then(|fields| payload::foveated_record(&fields));
            match record {
                Ok(record) => {
                    self.latest_foveated = Some(payload::foveated_callback(&record, [0; 52]));
                    self.stats.foveated_samples += 1;
                }
                Err(_) => self.stats.rejected_foveated_events += 1,
            }
            return Ok(None);
        }
        if opcode == 0x505 {
            let Some(sample) = decode_measurement(&msg.payload, offset_us, self.allow_partial)
            else {
                self.stats.rejected_wearable_samples += 1;
                return Ok(None);
            };
            let arrival =
                if self.association == Association::MatchingFrameId || self.latest.is_some() {
                    self.assembler.maximum().map(|_| now()).transpose()?
                } else {
                    None
                };
            if self.association == Association::MatchingFrameId {
                self.expire_matches(arrival);
                if arrival.is_some_and(|t| !t.is_finite()) {
                    self.stats.expired_match_samples += 1;
                    return Ok(None);
                }
            }
            self.latest_pupils = Some(sample.pupil_y);
            self.latest_convergence = sample.convergence;
            return Ok(self.associate_measurement(sample, arrival));
        }
        if self.association == Association::WearableOnly {
            return Ok(None);
        }
        let image = payload::decode(Kind::Image, &msg.payload)
            .and_then(|fields| payload::limited_image(&fields));
        let Ok(image) = image else {
            self.stats.rejected_image_events += 1;
            return Ok(None);
        };
        let image = Image {
            eye: image.eye,
            frame: image.sequence,
            timestamp: image.timestamp,
            pixels: image.pixels.to_vec(),
        };
        let arrival = self.assembler.maximum().map(|_| now()).transpose()?;
        let pushed = self.assembler.push(image, arrival);
        self.stats.expired_partial_images = self.assembler.expired();
        match pushed {
            Ok(Push::Paired(pair)) => {
                self.stats.stereo_pairs += 1;
                self.associate_images(pair, now)
            }
            Ok(Push::Pending | Push::Dropped) => Ok(None),
            Err(_) => Err(Error::Invalid("invalid limited-eye image assembler state")),
        }
    }

    fn expire_matches(&mut self, arrival: Option<f64>) {
        if let (Some(now), Some(limit)) = (arrival, self.assembler.maximum()) {
            self.stats.expired_match_samples +=
                expire(&mut self.images, now, limit) + expire(&mut self.measurements, now, limit);
            expire(&mut self.completed, now, limit);
        }
    }

    pub(crate) fn uses_htc_buffer(&self) -> bool {
        self.association == Association::HtcBuffer
    }

    pub(crate) fn htc_pixels(&mut self) -> Arc<[u8]> {
        let pixels = self
            .latest
            .get_or_insert_with(|| Timed::single(vec![0; PIXELS * 2].into(), None));
        Arc::clone(&pixels.value)
    }

    fn associate_measurement(
        &mut self,
        mut sample: Associated,
        arrival: Option<f64>,
    ) -> Option<Associated> {
        match self.association {
            Association::WearableOnly => Some(sample),
            Association::LatestImage => {
                let image = self.latest.as_ref()?;
                if let (Some(now), Some(limit)) = (arrival, self.assembler.maximum()) {
                    if image.stale(now, limit) {
                        self.latest = None;
                        self.stats.expired_image_samples += 1;
                        return None;
                    }
                }
                sample.pixels = Some(Arc::clone(&image.value));
                Some(sample)
            }
            Association::HtcBuffer => {
                sample.pixels = Some(self.htc_pixels());
                Some(sample)
            }
            Association::MatchingFrameId => {
                let id = sample.sequence as u32;
                if self.already_completed(id) {
                    return None;
                }
                if let Some(pixels) = take(&mut self.images, id) {
                    sample.pixels = Some(pixels);
                    remember(&mut self.completed, id, Timed::single((), arrival));
                    return Some(sample);
                }
                remember(&mut self.measurements, id, Timed::single(sample, arrival));
                None
            }
        }
    }

    fn associate_images(
        &mut self,
        Pair([first, second]): Pair,
        now: &mut impl FnMut() -> Result<f64>,
    ) -> Result<Option<Associated>> {
        let id = first.image.frame;
        let mut arrival = None;
        if self.association == Association::MatchingFrameId {
            if second.image.frame != id {
                self.stats.mismatched_image_pairs += 1;
                return Ok(None);
            }
            arrival = self.assembler.maximum().map(|_| now()).transpose()?;
            self.expire_matches(arrival);
            if self.already_completed(id) {
                return Ok(None);
            }
            if let (Some(t), Some(limit)) = (arrival, self.assembler.maximum()) {
                if [first.arrival, second.arrival]
                    .into_iter()
                    .flatten()
                    .any(|stamp| !(0.0..=limit).contains(&(t - stamp)))
                {
                    self.stats.expired_match_samples += 1;
                    return Ok(None);
                }
            }
        }
        let mut pixels = Vec::with_capacity(PIXELS * 2);
        for (a, b) in first
            .image
            .pixels
            .as_chunks::<100>()
            .0
            .iter()
            .zip(second.image.pixels.as_chunks::<100>().0)
        {
            pixels.extend_from_slice(a);
            pixels.extend_from_slice(b);
        }
        let pixels = Timed {
            value: Arc::from(pixels),
            arrivals: [first.arrival, second.arrival],
        };
        if self.association != Association::MatchingFrameId {
            self.latest = Some(pixels);
            return Ok(None);
        }
        if let Some(mut sample) = take(&mut self.measurements, id) {
            sample.pixels = Some(pixels.value);
            remember(&mut self.completed, id, Timed::single((), arrival));
            return Ok(Some(sample));
        }
        remember(&mut self.images, id, pixels);
        Ok(None)
    }

    fn already_completed(&self, id: u32) -> bool {
        self.completed.iter().any(|(done, _)| *done == id)
    }
}

fn decode_measurement(data: &[u8], offset_us: i64, allow_partial: bool) -> Option<Associated> {
    let fields = payload::decode(Kind::Wearable, data).ok()?;
    measurement(&fields, offset_us, allow_partial)
}

fn measurement(fields: &[Field], offset_us: i64, allow_partial: bool) -> Option<Associated> {
    let mut present = [false; 34];
    for field in fields {
        *present.get_mut(field.id as usize)? = true;
    }
    if !present[1] || !present[15] {
        return None;
    }
    if !allow_partial && (!present[1..=21].iter().all(|x| *x) || !present[26] || !present[27]) {
        return None;
    }
    let record = payload::wearable_record(fields).ok()?;
    let callback = payload::wearable_callback(&record, [0; 252]);
    let mut converted = [0; 460];
    Conversion::ServiceToSdk
        .convert(&callback, &mut converted, offset_us)
        .ok()?;
    let adjusted = u64::from_le_bytes(converted[8..16].try_into().unwrap());
    let sequence = i32::from_le_bytes(converted[16..20].try_into().unwrap());
    let mut verbose: [u8; 200] = converted[260..].try_into().unwrap();
    if allow_partial {
        // The native intermediate record starts zeroed. A missing pupil
        // value can therefore pass a >= 0 check. Mask each unavailable SDK
        // field explicitly, preserving the measured validity of present ones.
        let left: &[&[usize]] = &[&[2, 3], &[4, 5], &[6], &[7], &[16]];
        let right: &[&[usize]] = &[&[8, 9], &[10, 11], &[12], &[13], &[17]];
        let combined: &[&[usize]] = &[&[20, 21], &[18, 19]];
        for (start, groups) in [(0, left), (48, right), (96, combined)] {
            for (bit, ids) in groups.iter().enumerate() {
                if !ids.iter().all(|&id| present[id]) {
                    verbose[start] &= !(1 << bit);
                }
            }
        }
    }
    let pupil_y = [(16, 0x2c), (17, 0x5c)].map(|(id, offset)| {
        present[id].then(|| f32::from_le_bytes(verbose[offset..offset + 4].try_into().unwrap()))
    });
    let convergence = (present[28] && present[29]).then(|| WearableConvergence {
        valid: u32::from_le_bytes(converted[0xc8..0xcc].try_into().unwrap()) != 0,
        value: f32::from_le_bytes(converted[0xcc..0xd0].try_into().unwrap()),
        source_timestamp: u64::from_le_bytes(converted[..8].try_into().unwrap()),
    });
    Some(Associated {
        pupil_y,
        convergence,
        verbose,
        sequence,
        timestamp: htc_timestamp_ms(adjusted) as i32,
        pixels: None,
    })
}

#[cfg(test)]
mod tests;
