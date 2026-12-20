//! Byte-exact service/engine/HTC/SDK measurement conversion. No device I/O.
//! Flags are deliberately compared with 1 in service/HTC records, but with
//! zero in the engine's byte flags. Unwritten bytes belong to the caller.

const FLAGS: [usize; 6] = [0, 0x10, 0x20, 0x28, 0x30, 0x3c];
const VALUES: [(usize, usize); 6] = [
    (4, 12),
    (0x14, 12),
    (0x24, 4),
    (0x2c, 4),
    (0x34, 8),
    (0x40, 8),
];

fn u32_at(bytes: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(bytes[offset..offset + 4].try_into().unwrap())
}
fn u64_at(bytes: &[u8], offset: usize) -> u64 {
    u64::from_le_bytes(bytes[offset..offset + 8].try_into().unwrap())
}
fn put32(bytes: &mut [u8], offset: usize, value: u32) {
    bytes[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
}
fn put64(bytes: &mut [u8], offset: usize, value: u64) {
    bytes[offset..offset + 8].copy_from_slice(&value.to_le_bytes());
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    Length,
    ImprovementCount,
}

#[derive(Debug, Clone, Copy)]
#[repr(u32)]
pub enum Conversion {
    EngineEye = 1,
    EngineWearable = 2,
    HtcCallback = 3,
    SingleEye = 4,
    Verbose = 5,
    /// Zero-initialized intermediate engine, retained HTC and SDK outputs.
    ServiceToSdk = 6,
    /// Service's 16-byte header -> HTC's 24-byte header.
    Header = 7,
}

impl Conversion {
    pub fn sizes(self) -> (usize, usize) {
        match self {
            Self::EngineEye => (72, 72),
            Self::EngineWearable => (252, 248),
            Self::HtcCallback => (248, 260),
            Self::SingleEye => (72, 48),
            Self::Verbose => (252, 200),
            Self::ServiceToSdk => (252, 460),
            Self::Header => (16, 24),
        }
    }

    /// Validate every fallible condition before modifying the destination.
    pub fn convert(self, source: &[u8], output: &mut [u8], offset: i64) -> Result<(), Error> {
        if (source.len(), output.len()) != self.sizes() {
            return Err(Error::Length);
        }
        let count_offset = match self {
            Self::EngineWearable | Self::ServiceToSdk => Some(0xf0),
            Self::HtcCallback => Some(0xe8),
            _ => None,
        };
        if count_offset.is_some_and(|at| u32_at(source, at) > 10) {
            return Err(Error::ImprovementCount);
        }
        match self {
            Self::EngineEye => engine_eye(source, output),
            Self::EngineWearable => engine_wearable(source, output),
            Self::HtcCallback => htc_callback(source, output, offset),
            Self::SingleEye => single_eye(source, output),
            Self::Verbose => verbose(source, output),
            Self::ServiceToSdk => {
                let mut engine = [0; 248];
                engine_wearable(source, &mut engine);
                let (htc, sdk) = output.split_at_mut(260);
                htc_callback(&engine, htc, offset);
                verbose(&htc[..252], sdk);
            }
            Self::Header => header(source, output, offset),
        }
        Ok(())
    }
}

fn engine_eye(source: &[u8], output: &mut [u8]) {
    for flag in FLAGS {
        output[flag] = u8::from(u32_at(source, flag) == 1);
    }
    for (at, count) in VALUES {
        output[at..at + count].copy_from_slice(&source[at..at + count]);
    }
}

fn engine_wearable(source: &[u8], output: &mut [u8]) {
    output[..16].copy_from_slice(&source[..16]);
    for start in [0x10, 0x58] {
        engine_eye(&source[start..start + 72], &mut output[start..start + 72]);
    }
    for flag in [0xa0, 0xb0] {
        output[flag] = u8::from(u32_at(source, flag) == 1);
        output[flag + 4..flag + 16].copy_from_slice(&source[flag + 4..flag + 16]);
    }
    let count = u32_at(source, 0xf0);
    put32(output, 0xe8, count);
    for index in 0..count as usize {
        let value = u32_at(source, 0xc8 + 4 * index);
        put32(
            output,
            0xc0 + 4 * index,
            if value <= 4 { value + 1 } else { 0 },
        );
    }
    output[0xec] = u8::from(u32_at(source, 0xc0) == 1);
    output[0xf0..0xf4].copy_from_slice(&source[0xc4..0xc8]);
    output[0xf4] = u8::from(u32_at(source, 0xf4) == 1);
    output[0xf5] = u8::from(u32_at(source, 0xf8) == 1);
}

fn header(source: &[u8], output: &mut [u8], offset: i64) {
    let timestamp = u64_at(source, 0);
    put64(output, 0, timestamp);
    put64(output, 8, adjusted_timestamp(timestamp, offset));
    output[16..24].copy_from_slice(&source[8..16]);
}

fn htc_callback(source: &[u8], output: &mut [u8], offset: i64) {
    header(source, output, offset);
    for (start, target) in [(0x10, 0x18), (0x58, 0x60)] {
        for flag in FLAGS {
            put32(output, target + flag, u32::from(source[start + flag] != 0));
        }
        for (at, count) in VALUES {
            output[target + at..target + at + count]
                .copy_from_slice(&source[start + at..start + at + count]);
        }
    }
    for (start, target) in [(0xa0, 0xa8), (0xb0, 0xb8)] {
        put32(output, target, u32::from(source[start] != 0));
        output[target + 4..target + 16].copy_from_slice(&source[start + 4..start + 16]);
    }
    let count = u32_at(source, 0xe8);
    put32(output, 0xd0, count);
    for index in 0..count as usize {
        let value = u32_at(source, 0xc0 + 4 * index);
        if (1..=5).contains(&value) {
            put32(output, 0xd4 + 4 * index, value - 1);
        }
    }
    for (start, target) in [(0xec, 0xc8), (0xf4, 0xfc), (0xf5, 0x100)] {
        put32(output, target, u32::from(source[start] != 0));
    }
    output[0xcc..0xd0].copy_from_slice(&source[0xf0..0xf4]);
}

fn single_eye(source: &[u8], output: &mut [u8]) {
    let mut validity = u64_at(output, 0) & !31;
    for (bit, at) in FLAGS[..5].iter().enumerate() {
        if u32_at(source, *at) == 1 {
            validity |= 1 << bit;
        }
    }
    put64(output, 0, validity);
    for (start, target, count) in [
        (4, 8, 12),
        (0x14, 0x14, 12),
        (0x24, 0x20, 4),
        (0x2c, 0x24, 4),
        (0x34, 0x28, 8),
    ] {
        output[target..target + count].copy_from_slice(&source[start..start + count]);
    }
}

fn verbose(source: &[u8], output: &mut [u8]) {
    for (start, target) in [(0x18, 0), (0x60, 0x30)] {
        single_eye(&source[start..start + 72], &mut output[target..target + 48]);
    }
    let mut validity = u64_at(output, 0x60) & !31;
    for (bit, at) in [0xa8, 0xb8].iter().enumerate() {
        if u32_at(source, *at) == 1 {
            validity |= 1 << bit;
        }
    }
    put64(output, 0x60, validity);
    for (start, target, count) in [
        (0xac, 0x68, 12),
        (0xbc, 0x74, 12),
        (0xd0, 0x98, 4),
        (0xd4, 0x9c, 40),
    ] {
        output[target..target + count].copy_from_slice(&source[start..start + count]);
    }
}

pub fn adjusted_timestamp(timestamp: u64, offset: i64) -> u64 {
    timestamp.wrapping_add_signed(offset)
}

pub fn htc_timestamp_ms(timestamp: u64) -> u32 {
    timestamp as u32 / 1000
}

pub fn encode_clock_words(value: i64) -> (u32, u32) {
    ((value & 0xfffff) as u32, ((value >> 20) & 0xfffff) as u32)
}

/// Inputs must have already been checked as 20-bit words by the caller.
pub fn decode_clock_words(low: u32, high: u32) -> u64 {
    u64::from(low) | (u64::from(high) << 20)
}

pub fn linux_sdk_clock(nanoseconds: u64) -> u64 {
    (nanoseconds / 1000) & ((1 << 40) - 1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invalid_counts_do_not_write() {
        for kind in [
            Conversion::EngineWearable,
            Conversion::HtcCallback,
            Conversion::ServiceToSdk,
        ] {
            let (input_len, output_len) = kind.sizes();
            let mut input = vec![0; input_len];
            put32(&mut input, if input_len == 248 { 0xe8 } else { 0xf0 }, 11);
            let mut output = vec![0xa5; output_len];
            assert_eq!(
                kind.convert(&input, &mut output, 0),
                Err(Error::ImprovementCount)
            );
            assert_eq!(output, vec![0xa5; output_len]);
        }
    }

    #[test]
    fn clocks_wrap_in_source_order() {
        assert_eq!(adjusted_timestamp(0, -1), u64::MAX);
        assert_eq!(adjusted_timestamp(u64::MAX, 1), 0);
        assert_eq!(htc_timestamp_ms((1 << 32) + 999), 0);
        assert_eq!(encode_clock_words(-1), (0xfffff, 0xfffff));
        assert_eq!(linux_sdk_clock((1 << 40) * 1000 + 999), 0);
    }
}
