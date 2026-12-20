//! Recovered engine offset estimator. All timestamps are supplied by the caller.
//! No USB operations, clock probing, retry policy or system-clock reads here.
pub const LIMIT: u64 = 1 << 62;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Sample {
    pub before: u64,
    pub after: u64,
    pub device: u64,
}
impl Sample {
    pub fn delay(self) -> u64 {
        self.after - self.before
    }
    pub fn offset(self) -> i64 {
        ((self.before + self.after) / 2) as i64 - self.device as i64
    }
}
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Entry {
    pub identity: u64,
    pub sample: Sample,
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(i32)]
pub enum Error {
    Bounds = 10,
    Monotonic = 11,
    Exhausted = 12,
    Format = 13,
}

#[derive(Debug, Default)]
pub struct Estimator {
    revision: u64,
    samples: [Entry; 10],
    count: usize,
    selected: Option<Entry>,
    last: Option<Entry>,
    offset: Option<i64>,
}
impl Estimator {
    pub fn samples(&self) -> &[Entry] {
        &self.samples[..self.count]
    }
    pub fn last(&self) -> Option<Entry> {
        self.last
    }
    pub fn selected(&self) -> Option<Entry> {
        self.selected
    }
    pub fn offset(&self) -> Option<i64> {
        self.offset
    }
    pub fn revision(&self) -> u64 {
        self.revision
    }
    pub fn update(&mut self, sample: Sample) -> Result<bool, Error> {
        if sample.before >= LIMIT || sample.after >= LIMIT || sample.device >= LIMIT {
            return Err(Error::Bounds);
        }
        if sample.after < sample.before
            || self
                .samples()
                .last()
                .is_some_and(|s| sample.after < s.sample.after)
        {
            return Err(Error::Monotonic);
        }
        let identity = self.revision.checked_add(1).ok_or(Error::Exhausted)?;
        let entry = Entry { identity, sample };
        self.revision = identity;
        self.last = Some(entry);
        if sample.delay() > 6000 {
            return Ok(false);
        }
        if self.count == 10 {
            self.samples.copy_within(1..10, 0);
        } else {
            self.count += 1;
        }
        self.samples[self.count - 1] = entry;
        let mut selected = entry;
        let mut best = sample.delay();
        for old in self.samples().iter().rev() {
            let age = sample.after - old.sample.after;
            if age > 30_000_000 {
                break;
            }
            let weighted = (age / 30_000 + 1) * old.sample.delay();
            if weighted < best {
                selected = *old;
            }
            best = best.min(weighted);
        }
        self.selected = Some(selected);
        self.offset = Some(selected.sample.offset());
        Ok(true)
    }
    /// Explicit offset injection for recorded-data replay; not a device sample.
    pub fn set_offset(&mut self, offset: Option<i64>) {
        self.offset = offset;
    }
    pub fn reset(&mut self) {
        self.count = 0;
        self.samples.fill(Entry::default());
        self.selected = None;
        self.last = None;
        self.offset = None;
    }
}

pub fn legacy_request() -> [u8; 22] {
    let mut out = [0; 22];
    out[4] = 1;
    out
}
pub fn decode_legacy(data: &[u8]) -> Result<u64, Error> {
    if data.len() != 22 {
        return Err(Error::Format);
    }
    let seconds = u32::from_le_bytes(data[12..16].try_into().unwrap()) as u64;
    let micros = u32::from_le_bytes(data[16..20].try_into().unwrap()) as u64;
    Ok(seconds * 1_000_000 + micros)
}
pub fn decode_ctrl1(data: &[u8]) -> Result<u64, Error> {
    Ok(u64::from_le_bytes(
        data.try_into().map_err(|_| Error::Format)?,
    ))
}
/// Standard USB setup fields in little-endian byte order; timeout is host-owned.
pub fn setup(kind: u32) -> Result<[u8; 8], Error> {
    Ok(match kind {
        1 => [0xc1, 0x46, 1, 0, 0, 0, 8, 0],
        2 => [0x41, 0x45, 1, 0, 0, 0, 22, 0],
        3 => [0xc1, 0x45, 1, 0, 0, 0, 22, 0],
        _ => return Err(Error::Format),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn s(before: u64, delay: u64, device: u64) -> Sample {
        Sample {
            before,
            after: before + delay,
            device,
        }
    }
    #[test]
    fn slow_exchange_retains_selection_but_records_completion() {
        let mut e = Estimator::default();
        assert!(e.update(s(10000, 100, 9000)).unwrap());
        let selected = e.selected();
        assert_eq!(e.offset(), Some(1050));
        assert!(!e.update(s(12000, 6001, 10000)).unwrap());
        assert_eq!(e.selected(), selected);
        assert_eq!(e.samples().len(), 1);
        assert_eq!(e.last().unwrap().sample.delay(), 6001);
        assert_eq!(e.last().unwrap().identity, 2);
        // Monotonicity is against accepted history, not the last rejected sample.
        assert!(e.update(s(13000, 100, 12000)).unwrap());
    }
    #[test]
    fn window_ties_and_integer_age_weighting() {
        let mut e = Estimator::default();
        e.update(s(0, 1, 0)).unwrap();
        e.update(s(29999, 1, 20000)).unwrap();
        assert_eq!(e.selected(), e.last());
        e.reset();
        e.update(s(0, 1, 0)).unwrap();
        e.update(s(29999, 2, 20000)).unwrap(); // age=30000, weight=2: newest wins tie.
        assert_eq!(e.selected(), e.last());
        e.reset();
        e.update(s(0, 0, 0)).unwrap();
        e.update(s(29_999_999, 1, 0)).unwrap();
        assert_eq!(e.selected().unwrap().sample.after, 0);
        e.update(s(30_000_000, 1, 0)).unwrap();
        assert_ne!(e.selected().unwrap().sample.after, 0);
    }
    #[test]
    fn bounds_ring_negative_offset_and_reset() {
        let mut e = Estimator::default();
        for i in 0..12 {
            e.update(s(i * 100, 10, LIMIT - 1)).unwrap();
        }
        assert_eq!(e.samples().len(), 10);
        assert_eq!(e.samples()[0].sample.before, 200);
        let last = e.last();
        let offset = e.offset();
        assert_eq!(e.update(s(LIMIT, 0, 0)), Err(Error::Bounds));
        assert_eq!(e.update(s(0, 0, 0)), Err(Error::Monotonic));
        assert_eq!(e.last(), last);
        assert_eq!(e.offset(), offset);
        e.reset();
        assert_eq!(e.offset(), None);
        assert_eq!(e.last(), None);
        assert_eq!(e.selected(), None);
        e.update(s(LIMIT - 2, 1, LIMIT - 1)).unwrap();
        assert_eq!(e.offset(), Some(-1));
    }
    #[test]
    fn codec_extents_and_maximum_unsigned_clock() {
        let mut raw = [0; 22];
        raw[12..20].fill(255);
        assert_eq!(decode_legacy(&raw), Ok(u32::MAX as u64 * 1_000_001));
        assert_eq!(decode_ctrl1(&[255; 8]), Ok(u64::MAX));
        assert_eq!(decode_legacy(&raw[..21]), Err(Error::Format));
        assert_eq!(decode_ctrl1(&[0; 9]), Err(Error::Format));
        assert_eq!(legacy_request()[4], 1);
        assert_eq!(setup(1).unwrap()[6], 8);
        assert_eq!(setup(4), Err(Error::Format));
    }
}
