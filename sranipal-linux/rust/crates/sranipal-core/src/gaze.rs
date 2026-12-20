//! Original camera One-Euro gaze smoothing and sensitivity reset semantics.
//! Source EyeCameraModule.dll 1.3.1.1 scalar 0x4ad0, vector 0x39d0,
//! constructor/reset 0x2b90/0x2b00 and setter 0x41c0.
//! No clock is read: the caller supplies nonnegative monotonic seconds.

pub const FILTER_BYTES: usize = 0x58;
pub const FILTER_COUNT: usize = 18;
pub const BANK_BYTES: usize = FILTER_BYTES * FILTER_COUNT;
/// Migration state: enabled byte, seven reserved bytes, then original filters.
pub const STATE_BYTES: usize = 8 + BANK_BYTES;
pub const VERBOSE_BYTES: usize = 200;
// Original bank order: combined direction/origin, then left/right origin/direction.
// The vector dispatcher at 0x3a3b/0x3a86 swaps its first two bank arguments.
const VECTOR_OFFSETS: [usize; 6] = [0x74, 0x68, 0x08, 0x14, 0x38, 0x44];

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum InvalidInput {
    Sensitivity,
    Measurement,
    Timestamp,
}

fn check_factor(value: f64) -> Result<(), InvalidInput> {
    // Ordered comparisons deliberately accept quiet NaNs, as does the source.
    if value < 0.0 || value > 1.0 {
        Err(InvalidInput::Sensitivity)
    } else {
        Ok(())
    }
}

#[derive(Clone)]
pub struct GazeOneEuro {
    memory: [u8; FILTER_BYTES],
}
impl GazeOneEuro {
    pub fn new(sensitivity: f64) -> Result<Self, InvalidInput> {
        let mut result = Self {
            memory: [0; FILTER_BYTES],
        };
        result.reset(sensitivity)?;
        Ok(result)
    }
    pub fn from_state(memory: [u8; FILTER_BYTES]) -> Self {
        Self { memory }
    }
    pub fn state(&self) -> &[u8; FILTER_BYTES] {
        &self.memory
    }
    pub fn reset(&mut self, sensitivity: f64) -> Result<(), InvalidInput> {
        check_factor(sensitivity)?;
        for (o, value) in [
            (0, 120.0),
            (8, 1.0),
            (16, sensitivity),
            (24, 1.0),
            (32, -1.0),
            (40, 0.0),
            (48, 0.0),
            (64, 0.0),
            (72, 0.0),
        ] {
            self.set(o, value);
        }
        self.memory[56] = 0;
        self.memory[80] = 0;
        Ok(())
    }
    fn get(&self, o: usize) -> f64 {
        f64::from_le_bytes(self.memory[o..o + 8].try_into().unwrap())
    }
    fn set(&mut self, o: usize, value: f64) {
        self.memory[o..o + 8].copy_from_slice(&value.to_le_bytes());
    }
    fn alpha(&self, cutoff: f64) -> f64 {
        let tau = 1.0 / (std::f64::consts::TAU * cutoff);
        let interval = 1.0 / self.get(0);
        1.0 / (1.0 + tau / interval)
    }
    fn low_pass(&mut self, o: usize, value: f64, alpha: f64) -> f64 {
        let filtered = if self.memory[o + 16] != 0 {
            alpha * value + (1.0 - alpha) * self.get(o)
        } else {
            value
        };
        self.set(o, filtered);
        self.set(o + 8, value);
        self.memory[o + 16] = 1;
        filtered
    }
    fn check_time(&self, timestamp: f64) -> Result<(), InvalidInput> {
        if !timestamp.is_finite()
            || timestamp < 0.0
            || (self.get(32) >= 0.0 && timestamp < self.get(32))
        {
            Err(InvalidInput::Timestamp)
        } else {
            Ok(())
        }
    }
    pub fn step(&mut self, value: f64, timestamp: f64) -> Result<f64, InvalidInput> {
        if !value.is_finite() {
            return Err(InvalidInput::Measurement);
        }
        self.check_time(timestamp)?;
        if self.get(32) != -1.0 && timestamp != self.get(32) {
            self.set(0, 1.0 / (timestamp - self.get(32)));
        }
        self.set(32, timestamp);
        let derivative = if self.memory[56] != 0 {
            (value - self.get(48)) * self.get(0)
        } else {
            0.0
        };
        let derivative = self.low_pass(64, derivative, self.alpha(self.get(24)));
        let cutoff = self.get(8) + self.get(16) * derivative.abs();
        Ok(self.low_pass(40, value, self.alpha(cutoff)))
    }
}

#[derive(Clone)]
pub struct GazeBank {
    memory: [u8; STATE_BYTES],
}
impl GazeBank {
    pub fn new(sensitivity: f64) -> Result<Self, InvalidInput> {
        let mut result = Self {
            memory: [0; STATE_BYTES],
        };
        result.reset_filters(sensitivity)?;
        Ok(result)
    }
    pub fn from_state(memory: [u8; STATE_BYTES]) -> Self {
        Self { memory }
    }
    pub fn state(&self) -> &[u8; STATE_BYTES] {
        &self.memory
    }
    pub fn enabled(&self) -> bool {
        self.memory[0] != 0
    }
    fn filter(&self, index: usize) -> GazeOneEuro {
        let start = 8 + index * FILTER_BYTES;
        GazeOneEuro::from_state(self.memory[start..start + FILTER_BYTES].try_into().unwrap())
    }
    fn save(&mut self, index: usize, filter: &GazeOneEuro) {
        let start = 8 + index * FILTER_BYTES;
        self.memory[start..start + FILTER_BYTES].copy_from_slice(filter.state());
    }
    fn reset_filters(&mut self, sensitivity: f64) -> Result<(), InvalidInput> {
        check_factor(sensitivity)?;
        for index in 0..FILTER_COUNT {
            let mut filter = self.filter(index);
            filter.reset(sensitivity)?;
            self.save(index, &filter);
        }
        Ok(())
    }
    /// The caller owns the shared factor. Only the addressed bank is reset.
    /// Setting the same enabled value again is still a reset. One/NaN bypass
    /// without altering any filter history or its last configured beta.
    pub fn set_sensitivity(&mut self, sensitivity: f64) -> Result<(), InvalidInput> {
        check_factor(sensitivity)?;
        if sensitivity < 1.0 {
            self.reset_filters(sensitivity)?;
            self.memory[0] = 1;
        } else {
            self.memory[0] = 0;
        }
        Ok(())
    }
    /// Only the six vector fields are filtered. Validity flags, pupil values,
    /// openness, convergence and padding are copied unchanged from the input.
    /// Invalid input is rejected across all eighteen slots before any updates.
    pub fn apply(
        &mut self,
        verbose: &[u8; VERBOSE_BYTES],
        timestamp: f64,
    ) -> Result<[u8; VERBOSE_BYTES], InvalidInput> {
        let mut values = [0.0; FILTER_COUNT];
        for (group, offset) in VECTOR_OFFSETS.into_iter().enumerate() {
            for axis in 0..3 {
                let start = offset + 4 * axis;
                let value = f32::from_le_bytes(verbose[start..start + 4].try_into().unwrap());
                if !value.is_finite() {
                    return Err(InvalidInput::Measurement);
                }
                values[group * 3 + axis] = f64::from(value);
            }
        }
        for index in 0..FILTER_COUNT {
            self.filter(index).check_time(timestamp)?;
        }
        let mut output = *verbose;
        for (index, value) in values.into_iter().enumerate() {
            let mut filter = self.filter(index);
            let filtered = filter.step(value, timestamp)? as f32;
            self.save(index, &filter);
            if self.enabled() {
                let start = VECTOR_OFFSETS[index / 3] + 4 * (index % 3);
                output[start..start + 4].copy_from_slice(&filtered.to_le_bytes());
            }
        }
        Ok(output)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn scalar_first_repeated_tick_and_backwards_time() {
        let mut f = GazeOneEuro::new(0.007).unwrap();
        assert_eq!(f.step(2.0, 1.0), Ok(2.0));
        let value = f.step(4.0, 1.0).unwrap();
        assert!(value > 2.0 && value < 4.0);
        let before = *f.state();
        assert_eq!(f.step(3.0, 0.0), Err(InvalidInput::Timestamp));
        assert_eq!(f.state(), &before);
    }
    #[test]
    fn last_slot_rejection_preserves_entire_bank() {
        let mut bank = GazeBank::new(0.007).unwrap();
        bank.set_sensitivity(0.2).unwrap();
        bank.apply(&[0; 200], 1.0).unwrap();
        let before = *bank.state();
        let mut bad = [0; 200];
        bad[0x4c..0x50].copy_from_slice(&f32::NAN.to_le_bytes());
        assert_eq!(bank.apply(&bad, 2.0), Err(InvalidInput::Measurement));
        assert_eq!(bank.state(), &before);
    }
    #[test]
    fn bypass_keeps_advancing_and_reset_preserves_padding() {
        let mut bank = GazeBank::from_state([0xa5; STATE_BYTES]);
        bank.set_sensitivity(0.3).unwrap();
        assert_eq!(bank.state()[8 + 57], 0xa5);
        bank.apply(&[0; 200], 1.0).unwrap();
        let before = *bank.state();
        bank.set_sensitivity(f64::from_bits(0x7ff8000000000042))
            .unwrap();
        assert!(!bank.enabled());
        assert_eq!(&bank.state()[1..], &before[1..]);
        assert_eq!(bank.apply(&[0; 200], 2.0).unwrap(), [0; 200]);
        assert_ne!(&bank.state()[8..], &before[8..]);
    }
}
