use sranipal_core::control::{self, Error};
use std::panic::{catch_unwind, AssertUnwindSafe};

fn transform(action: u32, kind: u32, option: u32, input: &[u8]) -> Result<Vec<u8>, Error> {
    match action {
        1 => control::command_payload(kind, input),
        2 => control::decode_reply(kind, option, input),
        3 => {
            let scalar = |offset| f32::from_le_bytes(input[offset..offset + 4].try_into().unwrap());
            let values = match (kind, input.len()) {
                (1, 4) => control::lens_from_ipd(scalar(0))?.to_vec(),
                (2, 12) => control::point_from_htc([scalar(0), scalar(4), scalar(8)])?.to_vec(),
                _ => return Err(Error::Record),
            };
            Ok(values.iter().flat_map(|v| v.to_le_bytes()).collect())
        }
        4 => control::authorize(kind, input),
        5 if input.len() >= 4 => {
            let size = u32::from_le_bytes(input[..4].try_into().unwrap()) as usize;
            if ![40, 48].contains(&size) || input.len() < 4 + size {
                return Err(Error::Record);
            }
            control::tracker_record(&input[4 + size..], &input[4..4 + size])
        }
        6 => Ok(control::parse_tracker_uint32(input)?.to_le_bytes().to_vec()),
        7 if kind == 1670 => {
            let pairs = control::advanced_frequency_pairs(input)?;
            let mode = sranipal_core::advanced_frequency::select_mode(&pairs, option);
            let mut result = Vec::with_capacity(8);
            result.extend_from_slice(&(pairs.len() as u32).to_le_bytes());
            result.extend_from_slice(&mode.unwrap_or(0).to_le_bytes());
            Ok(result)
        }
        _ => Err(Error::Unsupported),
    }
}
/// Stateless byte bridge. Output and written are untouched on every failure.
/// Status 0 success, 1 argument/capacity, 3 panic; 10..23 control errors.
///
/// # Safety
/// Pointers must cover declared initialized buffers; written is usize-aligned
/// and disjoint from output. Input/output may alias; no concurrent mutation or
/// retained pointers. No device access is performed.
#[no_mangle]
pub unsafe extern "C" fn srl_control_transform(
    action: u32,
    kind: u32,
    option: u32,
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    written: *mut usize,
) -> i32 {
    if input.is_null()
        || output.is_null()
        || written.is_null()
        || !written.is_aligned()
        || input_len > control::MAX_PAYLOAD + 128
        || capacity > isize::MAX as usize
    {
        return 1;
    }
    let Some(end) = (output as usize).checked_add(capacity) else {
        return 1;
    };
    let Some(wend) = (written as usize).checked_add(std::mem::size_of::<usize>()) else {
        return 1;
    };
    if (input as usize).checked_add(input_len).is_none()
        || ((output as usize) < wend && (written as usize) < end)
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let result = match transform(
            action,
            kind,
            option,
            std::slice::from_raw_parts(input, input_len),
        ) {
            Ok(v) => v,
            Err(e) => return e as i32,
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
