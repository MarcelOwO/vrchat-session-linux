//! Eye-v1/v2 expression processing, independent of gaze estimation/inference.
//! Source: EyePredictionModule.dll 1.3.1.1 initializer 0x10200,
//! v1 0xefb0, v2 0xf8a0 and frown 0x11390; eye-postprocess-conformance.json.
//! Explicit state offsets and arithmetic precision preserve source asymmetries.

pub const STATE_BYTES: usize = 0x360;
pub const RAW_COUNT: usize = 5;
pub const OUTPUT_COUNT: usize = 30;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Version {
    V1,
    V2,
}
impl Version {
    pub fn outputs(self) -> usize {
        match self {
            Self::V1 => 6,
            Self::V2 => 30,
        }
    }
}
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct InvalidRaw;

#[derive(Clone)]
pub struct EyePostprocessor {
    memory: [u8; STATE_BYTES],
}

impl Default for EyePostprocessor {
    fn default() -> Self {
        Self::new()
    }
}

impl EyePostprocessor {
    pub fn new() -> Self {
        Self::initialize([0; STATE_BYTES])
    }
    pub fn from_state(memory: [u8; STATE_BYTES]) -> Self {
        Self { memory }
    }
    pub fn state(&self) -> &[u8; STATE_BYTES] {
        &self.memory
    }

    /// Original initializer writes only its identified fields. Retain padding,
    /// gains and every untouched byte even for an explicitly supplied buffer.
    pub fn initialize(memory: [u8; STATE_BYTES]) -> Self {
        let mut p = Self { memory };
        p.memory[0] = 0;
        p.memory[4..0x48].fill(0);
        p.fill(0x48, 4, 0.5);
        p.fill(0x58, 6, 0.1);
        p.memory[0x70..0x80].fill(0);
        p.fill(0x80, 2, 0.8);
        for offset in (0x88..0x248).step_by(0x20) {
            p.memory[offset + 0x1c] = 0;
        }
        for (offset, value, count) in [
            (0x258, 0.001, 1),
            (0x25c, 0.0, 1),
            (0x260, 0.5, 4),
            (0x290, 1.0, 4),
            (0x2a0, 0.5, 4),
            (0x2b0, 20.5, 2),
            (0x2b8, 0.5, 2),
            (0x2c0, 0.001, 2),
            (0x2c8, 0.05, 2),
            (0x2d0, 0.25, 2),
            (0x2e8, 1.0, 2),
            (0x2f0, 20.5, 2),
            (0x2f8, 0.5, 2),
            (0x300, 0.001, 2),
            (0x308, 0.25, 2),
            (0x310, 0.0, 2),
            (0x320, 0.0, 2),
            (0x338, 1.0, 2),
            (0x340, 20.5, 2),
            (0x348, 0.5, 2),
            (0x350, 0.001, 2),
            (0x358, 0.25, 2),
        ] {
            p.fill(offset, count, value);
        }
        p.memory[0x318] = 0;
        p.seti(0x31c, 0);
        for offset in (0x88..0x248).step_by(0x20) {
            let (mut initial, mut covariance, mut q, mut noise) = (0.1, 10.0, 0.001, 0.05);
            match offset {
                0x88 | 0xa8 => {
                    initial = 0.8;
                    noise = 20.5;
                }
                0xc8 | 0xe8 => {
                    initial = 0.8;
                    q = 0.02;
                }
                0x108 | 0x128 => {
                    initial = 0.5;
                    q = 0.02;
                }
                0x1c8 | 0x1e8 => {
                    covariance = 3.0;
                    q = 0.02;
                    noise = 20.5;
                }
                _ => {}
            }
            p.initialize_scalar(offset, initial, covariance, q, noise);
        }
        p
    }

    fn getf(&self, o: usize) -> f32 {
        f32::from_le_bytes(self.memory[o..o + 4].try_into().unwrap())
    }
    fn setf(&mut self, o: usize, v: f32) {
        self.memory[o..o + 4].copy_from_slice(&v.to_le_bytes());
    }
    fn geti(&self, o: usize) -> i32 {
        i32::from_le_bytes(self.memory[o..o + 4].try_into().unwrap())
    }
    fn seti(&mut self, o: usize, v: i32) {
        self.memory[o..o + 4].copy_from_slice(&v.to_le_bytes());
    }
    fn inc(&mut self, o: usize) -> i32 {
        let n = self.geti(o).wrapping_add(1);
        self.seti(o, n);
        n
    }
    fn fill(&mut self, o: usize, n: usize, v: f32) {
        for i in 0..n {
            self.setf(o + 4 * i, v);
        }
    }

    fn initialize_scalar(&mut self, o: usize, x: f32, covariance: f32, q: f32, noise: f32) {
        if self.memory[o + 0x1c] == 1 {
            return;
        }
        for (i, v) in [x, 1.0, 1.0, q, noise, covariance].into_iter().enumerate() {
            self.setf(o + i * 4, v);
        }
        self.memory[o + 0x1c] = 1;
    }
    fn scalar(&mut self, o: usize, measurement: f32) -> f32 {
        let x = self.getf(o + 4) * self.getf(o);
        self.setf(o, x);
        let covariance =
            ((self.getf(o + 4) * self.getf(o + 4)) * self.getf(o + 20)) + self.getf(o + 12);
        self.setf(o + 20, covariance);
        let gain = (covariance * self.getf(o + 8))
            / ((covariance * self.getf(o + 8)) * self.getf(o + 8) + self.getf(o + 16));
        self.setf(o + 24, gain);
        let residual = measurement - (self.getf(o + 8) * x);
        let x = x + (gain * residual);
        self.setf(o, x);
        self.setf(o + 20, (1.0 - (gain * self.getf(o + 8))) * covariance);
        x
    }
    fn reset_expression(&mut self, eye: usize) {
        self.fill(0x58 + eye * 8, 2, 0.1);
        for o in [0x148 + eye * 0x20, 0x208 + eye * 0x20] {
            self.memory[o + 0x1c] = 0;
            self.initialize_scalar(o, 0.1, 10.0, 0.001, 0.05);
        }
        self.seti(0x70 + 4 * eye, 0);
    }
    fn reset_absent(&mut self) {
        self.fill(0x248, 4, 0.5);
        self.fill(0x80, 2, 0.8);
        for o in [0x310, 0x314, 0x2d8, 0x2dc] {
            self.setf(o, 0.0);
        }
        for i in 0..4 {
            self.setf(0x48 + 4 * i, 0.5);
            self.setf(0x38 + 4 * i, 0.0);
            self.setf(0x290 + 4 * i, 1.0);
            self.setf(0x270 + 4 * i, 0.7);
        }
        self.fill(0x2e8, 2, 1.0);
    }
    fn begin(
        &mut self,
        raw_presence: f32,
        origins: [bool; 2],
        out: &mut [f32; OUTPUT_COUNT],
    ) -> bool {
        let present = origins[0] || origins[1] || raw_presence > 0.05;
        if !present {
            self.fill(0x58, 4, 0.1);
            for o in [0x148, 0x208, 0x168, 0x228] {
                self.memory[o + 0x1c] = 0;
                self.initialize_scalar(o, 0.1, 10.0, 0.001, 0.05);
            }
            self.seti(0x70, 0);
            self.seti(0x74, 0);
        }
        out[0] = if present { 1.0 } else { 0.0 };
        out[1] = out[0];
        if !present {
            if self.memory[0] == 1 {
                self.inc(4);
            }
            self.memory[0] = 1;
            self.seti(8, 0);
            if self.geti(4) > 5 {
                self.reset_absent();
                out[2] = 1.0;
                out[3] = 1.0;
            }
            return false;
        }
        if self.memory[0] == 0 {
            self.inc(8);
        }
        self.memory[0] = 0;
        self.seti(4, 0);
        self.geti(8) > 20
    }
    fn peak_baseline(&mut self, out: &[f32; OUTPUT_COUNT], eye: usize) {
        let o = 4 * eye;
        self.setf(0x280 + o, out[2 + eye]);
        let covariance = self.getf(0x290 + o) + self.getf(0x2c0 + o);
        self.setf(0x290 + o, covariance);
        let gain = covariance / (covariance + self.getf(0x2b0 + o));
        let baseline = self.getf(0x270 + o);
        let value = baseline + (gain * (self.getf(0x280 + o) - baseline));
        self.setf(0x270 + o, value);
        self.setf(0x290 + o, (1.0 - gain) * covariance);
        self.setf(0x80 + o, value);
    }
    fn invalid_baseline(&mut self, measurement: f32, eye: usize) {
        let o = 4 * eye;
        if self.inc(0x10 + o) <= 25 {
            return;
        }
        self.setf(0x2e0 + o, measurement);
        if eye == 1 {
            self.setf(0x2e8 + o, self.getf(0x2e8 + o) + self.getf(0x300 + o));
        }
        let profile = if 0.05 > (measurement - self.getf(0x38 + o)).abs() {
            o
        } else {
            o + 8
        };
        let covariance = self.getf(0x2e8 + o) + self.getf(0x300 + profile);
        self.setf(0x2e8 + o, covariance);
        let gain = covariance / (covariance + self.getf(0x2f0 + profile));
        let baseline = self.getf(0x2d8 + o);
        let value = baseline + (gain * (measurement - baseline));
        self.setf(0x2d8 + o, value);
        self.setf(0x2e8 + o, (1.0 - gain) * covariance);
        self.setf(0x38 + o, value);
        self.seti(0x10 + o, 0);
    }
    fn openness_wide(&mut self, raw: f32, eye: usize) -> (f32, f32) {
        let baseline = self.getf(0x80 + 4 * eye);
        let minimum = self.getf(0x38 + 4 * eye);
        if raw > baseline {
            let wide = (raw - baseline) / (self.getf(0x48 + 4 * eye) - baseline);
            let wide = self.scalar(0xc8 + 0x20 * eye, wide);
            return (1.0, if f64::from(wide) > 1.0 { 1.0 } else { wide });
        }
        if raw > minimum {
            return ((raw - minimum) / (baseline - minimum), 0.0);
        }
        (0.0, 0.0)
    }
    fn before_frown(
        &mut self,
        raw: &[f32; RAW_COUNT],
        origins: [bool; 2],
        out: &mut [f32; OUTPUT_COUNT],
    ) -> bool {
        if !self.begin(raw[0], origins, out) {
            return false;
        }
        out[2] = raw[1];
        out[3] = raw[2];
        if self.inc(0xc) > 15 {
            for eye in 0..2 {
                let left_mid = (self.getf(0x38) + self.getf(0x80)) / 2.0;
                let right_mid = (self.getf(0x3c) + self.getf(0x84)) / 2.0;
                if out[2] > left_mid && out[3] > right_mid {
                    let peak_mid = (self.getf(0x48 + 4 * eye) + self.getf(0x80 + 4 * eye)) / 2.0;
                    if self.geti(8) <= 200 || peak_mid > out[2 + eye] {
                        self.peak_baseline(out, eye);
                    }
                }
            }
            self.seti(0xc, 0);
        }
        for eye in 0..2 {
            if self.geti(8) > 200 {
                if out[eye + 2] > self.getf(0x48 + 4 * eye) {
                    self.setf(0x48 + 4 * eye, out[eye + 2]);
                }
            } else {
                self.setf(
                    0x48 + 4 * eye,
                    (f64::from(self.getf(0x80 + 4 * eye)) + 0.1) as f32,
                );
            }
        }
        for (eye, valid) in origins.into_iter().enumerate() {
            if valid {
                self.seti(0x10 + 4 * eye, 0);
            } else {
                self.invalid_baseline(out[2 + eye], eye);
            }
        }
        for eye in 0..2 {
            (out[2 + eye], out[4 + eye]) = self.openness_wide(raw[1 + eye], eye);
        }
        if out[2] > self.getf(0x80) && out[3] > self.getf(0x84) {
            if out[4] > out[5] {
                out[3] = 1.0;
                out[5] = out[4];
            } else if out[5] > out[4] {
                out[2] = 1.0;
                out[4] = out[5];
            }
        }
        for (eye, valid) in origins.into_iter().enumerate() {
            let o = 0x18 + 4 * eye;
            if f64::from(out[2 + eye]) < 0.05 && valid {
                self.inc(o);
            } else if f64::from(out[2 + eye]) >= 0.05 {
                self.seti(o, 0);
            }
            if self.geti(o) > 10 {
                out[2 + eye] = 0.1;
            }
        }
        true
    }
    fn frown_baseline(&mut self, measurement: f32, eye: usize) {
        let o = 4 * eye;
        if self.inc(0x20 + o) > 10 {
            return;
        }
        self.setf(0x330 + o, measurement);
        if eye == 1 {
            self.setf(0x338 + o, self.getf(0x338 + o) + self.getf(0x350 + o));
        }
        let profile = if 0.05 > (measurement - self.getf(0x28 + o)).abs() {
            o
        } else {
            o + 8
        };
        let covariance = self.getf(0x338 + o) + self.getf(0x350 + profile);
        self.setf(0x338 + o, covariance);
        let gain = covariance / (covariance + self.getf(0x340 + profile));
        let baseline = self.getf(0x328 + o);
        let value = baseline + (gain * (measurement - baseline));
        self.setf(0x328 + o, value);
        self.setf(0x338 + o, (1.0 - gain) * covariance);
        self.setf(0x28 + o, value);
    }
    fn frown(&mut self, raw: &[f32; RAW_COUNT], origins: [bool; 2], out: &mut [f32; OUTPUT_COUNT]) {
        for eye in 0..2 {
            if f64::from(out[2 + eye]) > 0.2 {
                if self.inc(0x78 + 4 * eye) > 50 {
                    self.reset_expression(eye);
                }
            } else {
                self.inc(0x70 + 4 * eye);
                self.seti(0x78 + 4 * eye, 0);
            }
        }
        for eye in 0..2 {
            if raw[3 + eye] > self.getf(0x58 + 8 * eye) {
                self.setf(0x58 + 8 * eye, raw[3 + eye]);
            }
        }
        let both_nonzero = (raw[3] * 10.0) != 0.0 && (raw[4] * 10.0) != 0.0;
        let no_origins = !origins[0] && !origins[1];
        if both_nonzero && f64::from(out[2]) <= 0.2 && f64::from(out[3]) <= 0.2 && no_origins {
            for eye in 0..2 {
                let o = 0x68 + 4 * eye;
                if raw[3 + eye] > self.getf(o) {
                    self.setf(o, raw[3 + eye]);
                }
                let value = self.scalar(0x188 + 0x20 * eye, self.getf(o));
                self.setf(o, value);
            }
        }
        for eye in 0..2 {
            let o = 0x58 + 8 * eye;
            let value = self.scalar(0x148 + 0x20 * eye, self.getf(o));
            self.setf(o, value);
        }
        if self.getf(0x5c) >= self.getf(0x58) {
            self.setf(0x5c, (f64::from(self.getf(0x58)) - 0.1).abs() as f32);
        }
        // Original right-eye path intentionally reads the LEFT maximum.
        if self.getf(0x64) >= self.getf(0x60) {
            self.setf(0x64, (f64::from(self.getf(0x58)) - 0.1).abs() as f32);
        }
        for (eye, valid) in origins.into_iter().enumerate() {
            out[6 + eye] = raw[3 + eye];
            if valid {
                self.seti(0x20 + 4 * eye, 0);
            } else {
                self.frown_baseline(out[6 + eye], eye);
                self.setf(0x5c + 8 * eye, self.getf(0x28 + 4 * eye));
            }
        }
        out[6] = 0.0;
        out[7] = 0.0;
        if self.geti(8) <= 200 {
            return;
        }
        if both_nonzero && f64::from(out[2]) < 0.1 && f64::from(out[3]) < 0.1 && no_origins {
            for eye in 0..2 {
                let ratio = raw[3 + eye] / self.getf(0x68 + 4 * eye);
                out[6 + eye] = self.scalar(0x108 + 0x20 * eye, ratio);
            }
        } else {
            for eye in 0..2 {
                let max = 0x58 + 8 * eye;
                let min = max + 4;
                if f64::from((self.getf(max) - self.getf(min)).abs()) <= 0.3
                    && f64::from(self.getf(max)) <= 1.0
                {
                    self.setf(max, (f64::from(self.getf(min)) + 0.3) as f32);
                }
                if f64::from(self.getf(min)) >= 0.6 {
                    self.setf(min, 0.0);
                }
                if raw[3 + eye] > self.getf(min) && self.getf(max) > self.getf(min) {
                    let ratio = (raw[3 + eye] - self.getf(min)) / (self.getf(max) - self.getf(min));
                    out[6 + eye] = self.scalar(0x108 + 0x20 * eye, ratio);
                }
            }
        }
        for eye in 0..2 {
            if out[6 + eye] <= 0.0 || f64::from(out[2 + eye]) > 0.2 {
                out[6 + eye] = 0.0;
            }
        }
    }

    /// Validity comes from the tracking source, never from the expression CNN.
    /// V1 skips frown processing and exposes only six slots of this array.
    /// Invalid raw vectors are rejected before changing any retained state.
    pub fn step(
        &mut self,
        version: Version,
        raw: &[f32; RAW_COUNT],
        origins: [bool; 2],
    ) -> Result<[f32; OUTPUT_COUNT], InvalidRaw> {
        if raw.iter().any(|x| !x.is_finite() || *x < 0.0) {
            return Err(InvalidRaw);
        }
        let mut out = [0.0; OUTPUT_COUNT];
        if self.before_frown(raw, origins, &mut out) && version == Version::V2 {
            self.frown(raw, origins, &mut out);
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn invalid_raw_keeps_state() {
        let mut p = EyePostprocessor::new();
        let before = *p.state();
        for bad in [f32::NAN, f32::INFINITY, -0.1] {
            assert_eq!(p.step(Version::V2, &[bad; 5], [false; 2]), Err(InvalidRaw));
            assert_eq!(p.state(), &before);
        }
    }
    #[test]
    fn restore_and_version_histories() {
        let mut p = EyePostprocessor::new();
        for _ in 0..250 {
            p.step(Version::V2, &[1.0, 0.8, 0.7, 0.4, 0.3], [true; 2])
                .unwrap();
        }
        let mut restored = EyePostprocessor::from_state(*p.state());
        for _ in 0..50 {
            assert_eq!(
                p.step(Version::V2, &[1.0, 0.4, 0.3, 0.9, 0.8], [false; 2]),
                restored.step(Version::V2, &[1.0, 0.4, 0.3, 0.9, 0.8], [false; 2])
            );
            assert_eq!(p.state(), restored.state());
        }
    }
    #[test]
    fn wrapping_presence_counter() {
        let mut p = EyePostprocessor::new();
        p.seti(8, i32::MAX);
        let out = p.step(Version::V2, &[1.0; 5], [true; 2]).unwrap();
        assert_eq!(p.geti(8), i32::MIN);
        assert_eq!(&out[2..], &[0.0; 28]);
    }
}
