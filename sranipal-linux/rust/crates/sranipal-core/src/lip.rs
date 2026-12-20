//! Lip-v1/v2 numerical processing. The byte layout preserves the original
//! 0x310-byte state for exact comparison and migration rollback.
//!
//! Source contracts: lip-postprocess-conformance.json,
//! lip-v1-postprocess-conformance.json and lip-prediction-lifetime-conformance.json.
//! This module contains no vendor executable, model, device or transport code.

pub const STATE_BYTES: usize = 0x310;
pub const RAW_COUNT: usize = 30;
pub const MAX_OUTPUTS: usize = 60;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Version {
    V1,
    V2,
}

impl Version {
    pub fn visible_outputs(self) -> usize {
        match self {
            Self::V1 => 27,
            Self::V2 => 60,
        }
    }

    /// V1's source writes one private extra slot; reserve it safely.
    pub fn storage_outputs(self) -> usize {
        match self {
            Self::V1 => 28,
            Self::V2 => 60,
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct InvalidRaw;

#[derive(Clone)]
pub struct LipPostprocessor {
    version: Version,
    memory: [u8; STATE_BYTES],
    output: [f32; MAX_OUTPUTS],
}

impl LipPostprocessor {
    pub fn new(version: Version) -> Self {
        let mut result = Self {
            version,
            memory: [0; STATE_BYTES],
            output: [0.0; MAX_OUTPUTS],
        };
        result.fill(0x90, 32, 0.5);
        result.setf(0x98, 0.7);
        for offset in [0x12c, 0x140, 0x160] {
            result.fill(offset, 4, 0.5);
        }
        result.setf(0x170, 20.5);
        result.setf(0x174, 0.001);
        result.setf(0x304, 0.5);
        result.setf(0x308, 0.25);
        if version == Version::V1 {
            result.setf(0x90, 0.7);
            result.setf(0x98, 0.5);
        }
        result
    }

    /// Restore a state checkpoint from the same version; output is overwritten
    /// on the next valid step. Callers retain lifecycle ownership.
    pub fn from_state(version: Version, memory: [u8; STATE_BYTES]) -> Self {
        Self {
            version,
            memory,
            output: [0.0; MAX_OUTPUTS],
        }
    }

    pub fn state(&self) -> &[u8; STATE_BYTES] {
        &self.memory
    }
    pub fn storage(&self) -> &[f32] {
        &self.output[..self.version.storage_outputs()]
    }
    pub fn expressions_active(&self) -> bool {
        self.geti(0x114) > 25
    }

    fn getf(&self, offset: usize) -> f32 {
        f32::from_le_bytes(self.memory[offset..offset + 4].try_into().unwrap())
    }
    fn setf(&mut self, offset: usize, value: f32) {
        self.memory[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
    }
    fn geti(&self, offset: usize) -> i32 {
        i32::from_le_bytes(self.memory[offset..offset + 4].try_into().unwrap())
    }
    fn seti(&mut self, offset: usize, value: i32) {
        self.memory[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
    }
    fn increment(&mut self, offset: usize) {
        self.seti(offset, self.geti(offset).wrapping_add(1));
    }
    fn fill(&mut self, offset: usize, count: usize, value: f32) {
        for index in 0..count {
            self.setf(offset + 4 * index, value);
        }
    }
    fn split(&mut self, value: f32, neutral: f32, first: usize, second: usize) {
        if neutral > value {
            self.output[first] = (neutral - value) / neutral;
        } else {
            self.output[second] = (value - neutral) / (1.0 - neutral);
        }
    }

    /// Validate before modifying any state. Arithmetic order and float widths
    /// are intentional; avoid fast-math or replacing expressions with mul_add.
    pub fn step(&mut self, raw: &[f32; RAW_COUNT]) -> Result<&[f32], InvalidRaw> {
        if raw.iter().any(|value| !value.is_finite() || *value < 0.0) {
            return Err(InvalidRaw);
        }
        self.output.fill(0.0);
        if f64::from(raw[0]) < 0.4 {
            if self.memory[0x118] == 1 {
                self.increment(0x110);
            }
            self.memory[0x118] = 1;
            self.seti(0x114, 0);
            if self.geti(0x110) > 25 {
                let legacy = self.version == Version::V1;
                self.output[if legacy { 26 } else { 37 }] = raw[0];
                for offset in [0x12c, 0x140, 0x160] {
                    self.fill(offset, 4, 0.5);
                }
                for offset in [0x178, 0x280] {
                    self.fill(offset, if legacy { 27 } else { 33 }, 0.0);
                }
                self.fill(0x90, if legacy { 27 } else { 32 }, 0.5);
                self.setf(if legacy { 0x90 } else { 0x98 }, 0.7);
            }
        } else {
            if self.memory[0x118] == 0 {
                self.increment(0x114);
            }
            self.memory[0x118] = 0;
            self.seti(0x110, 0);
            if self.expressions_active() {
                self.adapt_neutral(raw);
                if self.version == Version::V1 {
                    self.legacy(raw);
                } else {
                    self.modern(raw);
                }
            }
        }
        Ok(&self.output[..self.version.visible_outputs()])
    }

    fn adapt_neutral(&mut self, raw: &[f32; RAW_COUNT]) {
        let count = if self.version == Version::V1 { 3 } else { 4 };
        for (index, source) in [1, 5, 6, 2].into_iter().take(count).enumerate() {
            self.setf(0x11c + index * 4, raw[source]);
        }
        if self.geti(0x114) <= 150 {
            return;
        }
        self.increment(0x13c);
        if self.geti(0x13c) <= 12 {
            return;
        }
        for index in 0..4 {
            let offset = index * 4;
            let current = self.getf(0x11c + offset);
            let diff = f64::from((current - self.getf(0x12c + offset)).abs());
            if diff < 0.2 || (index == 3 && diff < 0.55 && f64::from(current) < 0.9) {
                self.setf(0x150 + offset, current);
                let p = self.getf(0x160 + offset) + self.getf(0x174);
                let gain = p / (p + self.getf(0x170));
                let previous = self.getf(0x140 + offset);
                let new = (current - previous) * gain + previous;
                self.setf(0x140 + offset, new);
                self.setf(0x160 + offset, (1.0 - gain) * p);
                self.setf(0x12c + offset, new);
            }
        }
        self.seti(0x13c, 0);
    }

    fn filter(&mut self, count: usize) {
        for index in 0..count {
            let value = self.output[index];
            self.setf(0x1fc + index * 4, value);
            let p = self.getf(0x280 + index * 4) + self.getf(0x308);
            let gain = p / (p + self.getf(0x304));
            let previous = self.getf(0x178 + index * 4);
            let filtered = (value - previous) * gain + previous;
            self.setf(0x280 + index * 4, (1.0 - gain) * p);
            self.setf(0x178 + index * 4, filtered);
            self.output[index] = filtered;
        }
    }

    fn legacy(&mut self, raw: &[f32; RAW_COUNT]) {
        self.split(raw[1], self.getf(0x12c), 1, 2);
        if raw[2] > self.getf(0x138) {
            self.output[0] = raw[2] - self.getf(0x138);
        }
        self.output[3..5].copy_from_slice(&raw[3..5]);
        self.split(raw[5], self.getf(0x130), 24, 25);
        self.split(raw[6], self.getf(0x134), 7, 8);
        self.output[5] = (raw[7] + raw[8]) * 0.5;
        self.output[6] = raw[9];
        for (dst, src) in [
            (9, 10),
            (10, 11),
            (11, 12),
            (12, 13),
            (13, 14),
            (14, 15),
            (19, 16),
            (22, 17),
            (23, 18),
            (20, 19),
            (21, 20),
            (16, 21),
            (15, 22),
            (17, 23),
            (26, 24),
        ] {
            self.output[dst] = raw[src];
        }
        for (src, first, second) in [(10, 22, 23), (11, 20, 21)] {
            if raw[src] > 0.05_f32 {
                let adjustment = raw[src] * 0.7_f32;
                self.output[first] -= adjustment;
                self.output[second] -= adjustment;
            }
        }
        for index in 0..26 {
            let offset = 0x90 + index * 4;
            let mut peak = self.getf(offset);
            if self.output[index] > peak {
                peak = self.output[index];
                self.setf(offset, peak);
            }
            self.output[index] /= peak;
        }
        self.filter(26);
        self.output[27] = raw[0];
    }

    fn modern(&mut self, raw: &[f32; RAW_COUNT]) {
        self.split(raw[1], self.getf(0x12c), 0, 1);
        if raw[2] > self.getf(0x138) {
            self.output[2] = raw[2] - self.getf(0x138);
        }
        self.output[3..5].copy_from_slice(&raw[3..5]);
        self.split(raw[5], self.getf(0x130), 5, 6);
        self.split(raw[6], self.getf(0x134), 7, 8);
        self.output[9..32].copy_from_slice(&raw[7..30]);
        for index in 0..32 {
            let offset = 0x90 + index * 4;
            let mut peak = self.getf(offset);
            if self.output[index] > peak {
                peak = self.output[index];
                self.setf(offset, peak);
            }
            if index <= 26 || f64::from(peak) >= 0.502 {
                self.output[index] /= peak;
            }
        }
        self.output[41] = self.output[26];
        if f64::from(self.output[31]) > 0.4 {
            self.output[26] = (f64::from(self.output[26]) * 1.5) as f32;
            self.output[27..31].fill(0.0);
        }
        if self.output[30] > self.output[29] {
            self.output[29] = 0.0;
        } else {
            self.output[30] = 0.0;
        }
        if self.output[27] > self.output[28] {
            self.output[28] = 0.0;
        } else {
            self.output[27] = 0.0;
        }
        let o = &mut self.output;
        let f = |index: usize| f64::from(o[index]);
        let mixed = if f(30) > 0.1 {
            Some(f(30) + 0.2 + f(27) * 0.2 + f(28) * 0.2)
        } else if f(29) > 0.2 && f(3) < 0.6 && f(26) > 0.2 {
            Some(f(29) + 0.12 + f(27) * 0.2 + f(28) * 0.2)
        } else if f(27) > 0.2 && f(3) < 0.6 && f(26) > 0.3 {
            Some(f(29) * 0.2 + f(27) + 0.12 + f(30) * 0.2)
        } else if f(28) > 0.2 && f(3) < 0.6 && f(26) > 0.3 {
            Some(f(29) * 0.2 + f(28) + 0.12 + f(30) * 0.2)
        } else {
            None
        };
        if let Some(value) = mixed {
            o[32] = value as f32;
            o[26] = 1.0;
        } else if f64::from(o[26]) < 0.4 {
            o[26] /= 0.4_f32;
            o[32] = 0.0;
        } else {
            o[32] = (o[26] - 0.4_f32) / 0.6_f32;
            o[26] = 1.0;
        }
        if f64::from(o[3]) < 0.05 {
            o[26..33].fill(0.0);
        }
        self.filter(33);
        if f64::from(self.output[32]) > 0.05 {
            self.output[26] = 1.0;
        }
        for (dst, first, second) in [(33, 28, 29), (34, 27, 29), (35, 28, 30), (36, 27, 30)] {
            self.output[dst] = self.output[first] * self.output[second];
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_bad_raw_without_changing_state_or_output() {
        for version in [Version::V1, Version::V2] {
            let mut p = LipPostprocessor::new(version);
            for _ in 0..200 {
                p.step(&[0.8; 30]).unwrap();
            }
            let saved = p.clone();
            for bad in [f32::NAN, f32::INFINITY, -0.1] {
                let mut raw = [0.8; 30];
                raw[17] = bad;
                assert_eq!(p.step(&raw), Err(InvalidRaw));
                assert_eq!(p.memory, saved.memory);
                assert_eq!(p.output, saved.output);
            }
        }
    }

    #[test]
    fn checkpoints_resume_every_state_byte_and_output() {
        for version in [Version::V1, Version::V2] {
            let mut p = LipPostprocessor::new(version);
            for i in 0..400 {
                let raw = [if (180..220).contains(&i) { 0.1 } else { 0.8 }; 30];
                let mut restored = LipPostprocessor::from_state(version, *p.state());
                assert_eq!(p.step(&raw).unwrap(), restored.step(&raw).unwrap());
                assert_eq!(p.state(), restored.state());
            }
        }
    }

    #[test]
    fn counter_increment_wraps_like_source_int32() {
        let mut p = LipPostprocessor::new(Version::V2);
        p.seti(0x114, i32::MAX);
        p.step(&[0.8; 30]).unwrap();
        assert_eq!(p.geti(0x114), i32::MIN);
        assert!(!p.expressions_active());
    }
}
