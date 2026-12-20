//! Project synchronized eye expressions onto an x86-64 SRanipal SDK v2 frame.
//! A byte array preserves the measured record, including its ABI padding.
use crate::gaze::VERBOSE_BYTES;
use std::fmt;

pub const FRAME_BYTES: usize = 240;
const LEFT_EYE: usize = 16;
const RIGHT_EYE: usize = 64;
const COMBINED_EYE: usize = 112;
const CONVERGENCE_VALID: usize = 160;
const CONVERGENCE_MM: usize = 164;
const IMPROVEMENT_COUNT: usize = 168;
const LEFT_EXPRESSION: usize = 216;
const RIGHT_EXPRESSION: usize = 228;
const OPENNESS: usize = 36;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    InvalidBoolean,
    ImprovementCount,
    NonfiniteFrame,
    MetadataMismatch,
    OriginValidityMismatch,
    NonfiniteExpression,
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::InvalidBoolean => "SDK boolean fields must be 0 or 1",
            Self::ImprovementCount => "SDK improvement count must be in 0..10",
            Self::NonfiniteFrame => "non-finite SDK eye frame field",
            Self::MetadataMismatch => "expression and measured gaze metadata differ",
            Self::OriginValidityMismatch => "expression and measured gaze origin validity differ",
            Self::NonfiniteExpression => "non-finite processed eye expression",
        })
    }
}
impl std::error::Error for Error {}

fn word(bytes: &[u8], offset: usize) -> [u8; 4] {
    bytes[offset..offset + 4].try_into().unwrap()
}

/// Validate a raw SDK camera measurement, preserving opaque masks, padding,
/// improvement codes, and unused improvement slots.
pub fn validate_verbose(verbose: &[u8; VERBOSE_BYTES]) -> Result<(), Error> {
    if verbose[CONVERGENCE_VALID - LEFT_EYE] > 1 {
        return Err(Error::InvalidBoolean);
    }
    if !(0..=10).contains(&i32::from_le_bytes(word(
        verbose,
        IMPROVEMENT_COUNT - LEFT_EYE,
    ))) {
        return Err(Error::ImprovementCount);
    }
    // Each SingleEye begins with a uint64 validity mask followed by ten floats.
    let mut fields = [LEFT_EYE, RIGHT_EYE, COMBINED_EYE]
        .map(|offset| offset - LEFT_EYE)
        .into_iter()
        .flat_map(|eye| (eye + 8..eye + 48).step_by(4))
        .chain([CONVERGENCE_MM - LEFT_EYE]);
    if fields.any(|offset| !f32::from_le_bytes(word(verbose, offset)).is_finite()) {
        return Err(Error::NonfiniteFrame);
    }
    Ok(())
}

/// Validate declared SDK fields while allowing every bit pattern in padding,
/// validity masks and unused improvement slots.
pub fn validate_frame(frame: &[u8; FRAME_BYTES]) -> Result<(), Error> {
    if frame[0] > 1 {
        return Err(Error::InvalidBoolean);
    }
    validate_verbose(
        frame[LEFT_EYE..LEFT_EYE + VERBOSE_BYTES]
            .try_into()
            .unwrap(),
    )?;
    if (LEFT_EXPRESSION..FRAME_BYTES)
        .step_by(4)
        .any(|offset| !f32::from_le_bytes(word(frame, offset)).is_finite())
    {
        return Err(Error::NonfiniteFrame);
    }
    Ok(())
}

/// Replace expression fields of an already assembled SDK frame. Its measurement
/// and the selected prediction belong to the same captured publication.
pub fn replace_expressions(
    frame: &[u8; FRAME_BYTES],
    processed: &[f32; 30],
) -> Result<[u8; FRAME_BYTES], Error> {
    project_expressions(
        frame,
        i32::from_le_bytes(word(frame, 4)),
        i32::from_le_bytes(word(frame, 8)),
        frame[LEFT_EYE] & 1 != 0,
        frame[RIGHT_EYE] & 1 != 0,
        processed,
    )
}

/// Preserve sequence, timestamp, gaze, pupil fields and validity. Assign SDK
/// byte zero directly from processed[0] > 0, as the consumer does.
pub fn project_expressions(
    measured: &[u8; FRAME_BYTES],
    sequence: i32,
    timestamp: i32,
    left_origin_valid: bool,
    right_origin_valid: bool,
    processed: &[f32; 30],
) -> Result<[u8; FRAME_BYTES], Error> {
    validate_frame(measured)?;
    if i32::from_le_bytes(word(measured, 4)) != sequence
        || i32::from_le_bytes(word(measured, 8)) != timestamp
    {
        return Err(Error::MetadataMismatch);
    }
    if (measured[LEFT_EYE] & 1 != 0) != left_origin_valid
        || (measured[RIGHT_EYE] & 1 != 0) != right_origin_valid
    {
        return Err(Error::OriginValidityMismatch);
    }
    if processed.iter().any(|value| !value.is_finite()) {
        return Err(Error::NonfiniteExpression);
    }
    let mut frame = *measured;
    frame[0] = u8::from(processed[0] > 0.);
    // The model interleaves the two eyes for each field. The SDK stores
    // openness in SingleEye and groups wide/squeeze/frown separately by eye.
    let offsets = [
        LEFT_EYE + OPENNESS,
        RIGHT_EYE + OPENNESS,
        LEFT_EXPRESSION,
        RIGHT_EXPRESSION,
        LEFT_EXPRESSION + 4,
        RIGHT_EXPRESSION + 4,
        LEFT_EXPRESSION + 8,
        RIGHT_EXPRESSION + 8,
    ];
    for (offset, value) in offsets.into_iter().zip(&processed[2..10]) {
        frame[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
    }
    Ok(frame)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn projection_preserves_all_unassigned_bytes_and_sign_bits() {
        // 0xa5a5a5a5 is a finite float. Filling the whole record this way
        // exposes accidental zeroing of any padding or unassigned field.
        let mut input = [0xa5; FRAME_BYTES];
        input[0] = 0;
        input[4..8].copy_from_slice(&i32::MIN.to_le_bytes());
        input[8..12].copy_from_slice(&i32::MAX.to_le_bytes());
        input[64] = 0xfe; // bits other than origin validity are immaterial
        input[160] = 1;
        input[168..172].copy_from_slice(&10i32.to_le_bytes());
        let mut processed = std::array::from_fn(|index| -(index as f32));
        processed[0] = f32::from_bits(1);
        processed[2] = -0.;
        let actual =
            project_expressions(&input, i32::MIN, i32::MAX, true, false, &processed).unwrap();

        let mut expected = input;
        expected[0] = 1;
        for (offset, index) in [
            (52, 2),
            (100, 3),
            (216, 4),
            (220, 6),
            (224, 8),
            (228, 5),
            (232, 7),
            (236, 9),
        ] {
            expected[offset..offset + 4].copy_from_slice(&processed[index].to_le_bytes());
        }
        assert_eq!(actual, expected);
        assert_eq!(input[0], 0);
        for v in [0., -0., -1.] {
            processed[0] = v;
            let projected =
                project_expressions(&actual, i32::MIN, i32::MAX, true, false, &processed).unwrap();
            assert_eq!(projected[0], 0);
        }
    }

    #[test]
    fn validates_every_float_even_if_invalid_or_about_to_be_overwritten() {
        let offsets = (24..64)
            .step_by(4)
            .chain((72..112).step_by(4))
            .chain((120..160).step_by(4))
            .chain([164])
            .chain((216..240).step_by(4));
        for offset in offsets {
            for bad in [f32::INFINITY, f32::NEG_INFINITY, f32::NAN] {
                let mut f = [0; FRAME_BYTES];
                f[offset..offset + 4].copy_from_slice(&bad.to_le_bytes());
                assert_eq!(
                    project_expressions(&f, 0, 0, false, false, &[0.; 30]),
                    Err(Error::NonfiniteFrame),
                    "offset {offset}"
                );
            }
        }
        for index in 0..30 {
            let mut values = [0.; 30];
            values[index] = f32::NAN;
            assert_eq!(
                project_expressions(&[0; FRAME_BYTES], 0, 0, false, false, &values),
                Err(Error::NonfiniteExpression)
            );
        }
    }

    #[test]
    fn rejects_invalid_booleans_counts_metadata_and_either_mismatched_origin_bit() {
        let zero = [0; FRAME_BYTES];
        for offset in [0, 160] {
            let mut f = zero;
            f[offset] = 2;
            assert_eq!(validate_frame(&f), Err(Error::InvalidBoolean));
        }
        for n in [i32::MIN, -1, 11, i32::MAX] {
            let mut f = zero;
            f[168..172].copy_from_slice(&n.to_le_bytes());
            assert_eq!(validate_frame(&f), Err(Error::ImprovementCount));
        }
        for (sequence, timestamp) in [(1, 0), (0, -1)] {
            assert_eq!(
                project_expressions(&zero, sequence, timestamp, false, false, &[0.; 30]),
                Err(Error::MetadataMismatch)
            );
        }
        for (left, right) in [(true, false), (false, true), (true, true)] {
            assert_eq!(
                project_expressions(&zero, 0, 0, left, right, &[0.; 30]),
                Err(Error::OriginValidityMismatch)
            );
        }
    }
}
