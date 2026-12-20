//! Stateless payload bridge; computation completes before any output stores.
use sranipal_core::payload::{self, Error, Kind};
use std::panic::{catch_unwind, AssertUnwindSafe};

fn transform(action: u32, kind: Kind, input: &[u8]) -> Result<Vec<u8>, Error> {
    Ok(match action {
        1 => payload::pack_fields(&payload::decode(kind, input)?)?,
        2 => {
            let fields = payload::unpack_fields(kind, input)?;
            match kind {
                Kind::Wearable => payload::wearable_record(&fields)?.to_vec(),
                Kind::Foveated => payload::foveated_record(&fields)?.to_vec(),
                Kind::Image => {
                    let collection = payload::image_collection(&fields)?;
                    let mut out = collection.record.to_vec();
                    out.extend(collection.blob);
                    out
                }
            }
        }
        3 => match (kind, input.len()) {
            (Kind::Wearable, 208 | 460) => payload::wearable_callback(
                input[..208].try_into().unwrap(),
                if input.len() == 460 {
                    input[208..].try_into().unwrap()
                } else {
                    [0; 252]
                },
            )
            .to_vec(),
            (Kind::Foveated, 56 | 108) => payload::foveated_callback(
                input[..56].try_into().unwrap(),
                if input.len() == 108 {
                    input[56..].try_into().unwrap()
                } else {
                    [0; 52]
                },
            )
            .to_vec(),
            _ => return Err(Error::CallbackSize),
        },
        4 if kind == Kind::Image && input.len() >= 48 => {
            let word = |offset| u64::from_le_bytes(input[offset..offset + 8].try_into().unwrap());
            payload::sample_region(
                &input[48..],
                payload::LimitedRegion {
                    eye: word(0),
                    width: word(8),
                    height: word(16),
                    stride: word(24),
                    offset: word(32),
                    bits: word(40),
                },
            )?
            .to_vec()
        }
        5 if kind == Kind::Image => {
            let image = payload::limited_image(&payload::unpack_fields(kind, input)?)?;
            let mut out = Vec::with_capacity(10016);
            out.extend(image.eye.to_le_bytes());
            out.extend(image.sequence.to_le_bytes());
            out.extend(image.timestamp.to_le_bytes());
            out.extend(image.pixels);
            out
        }
        _ => return Err(Error::Transform),
    })
}

/// Transform a bounded event or source-layout record. No device operations.
/// Status 0 success; 1 arguments/capacity; 3 panic; 10..39 payload errors
/// (see sranipal_payload.h).
/// Both output and written remain untouched on every failure.
///
/// # Safety
/// Non-null pointers must cover the declared initialized readable/writable
/// regions. `written` must be usize-aligned and must not overlap output.
/// Input and output may overlap. No concurrent mutation or retained pointers.
#[no_mangle]
pub unsafe extern "C" fn srl_payload_transform(
    action: u32,
    kind: u32,
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    written: *mut usize,
) -> i32 {
    let kind = match kind {
        1 => Kind::Wearable,
        2 => Kind::Foveated,
        3 => Kind::Image,
        _ => return 1,
    };
    if !(1..=5).contains(&action)
        || input.is_null()
        || output.is_null()
        || written.is_null()
        || !written.is_aligned()
        || input_len > isize::MAX as usize
        || capacity > isize::MAX as usize
    {
        return 1;
    }
    if (input as usize).checked_add(input_len).is_none() {
        return 1;
    }
    let Some(out_end) = (output as usize).checked_add(capacity) else {
        return 1;
    };
    let Some(written_end) = (written as usize).checked_add(std::mem::size_of::<usize>()) else {
        return 1;
    };
    if (output as usize) < written_end && (written as usize) < out_end {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let result = transform(action, kind, std::slice::from_raw_parts(input, input_len));
        let result = match result {
            Ok(result) => result,
            Err(error) => return error as i32,
        };
        if result.len() > capacity {
            return 1;
        }
        std::ptr::copy_nonoverlapping(result.as_ptr(), output, result.len());
        written.write(result.len());
        0
    }))
    .unwrap_or(3)
}
