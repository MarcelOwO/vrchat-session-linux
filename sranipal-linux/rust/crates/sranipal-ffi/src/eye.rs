//! C boundary for independently owned eye expression states.
use sranipal_core::eye::{EyePostprocessor, Version, RAW_COUNT, STATE_BYTES};
use std::panic::{catch_unwind, AssertUnwindSafe};

fn version(value: u32) -> Option<Version> {
    match value {
        1 => Some(Version::V1),
        2 => Some(Version::V2),
        _ => None,
    }
}

/// Apply the source initializer while preserving its untouched bytes.
/// Status 0 success, 1 invalid argument, 3 caught panic.
///
/// # Safety
/// `state` must cover `state_len` initialized, readable and writable bytes.
/// The buffer must not be concurrently modified. No pointer is retained.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_initialize(state: *mut u8, state_len: usize) -> i32 {
    if state.is_null() || state_len != STATE_BYTES {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let mut memory = [0; STATE_BYTES];
        std::ptr::copy_nonoverlapping(state, memory.as_mut_ptr(), STATE_BYTES);
        let processor = EyePostprocessor::initialize(memory);
        std::ptr::copy_nonoverlapping(processor.state().as_ptr(), state, STATE_BYTES);
        0
    }))
    .unwrap_or(3)
}

/// Process one eye raw vector. Only successful computation commits buffers.
/// Status 0 success, 1 arguments, 2 invalid raw values, 3 caught panic.
///
/// # Safety
/// Pointers must cover their specified lengths; raw/output must be f32 aligned.
/// State is initialized, readable and writable. Writable state/output regions
/// must not overlap. Buffers must not be concurrently modified. No pointer is
/// retained. Origin validity is exactly 0/1, supplied by the tracking source.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_step(
    kind: u32,
    state: *mut u8,
    state_len: usize,
    raw: *const f32,
    raw_len: usize,
    left_origin_valid: u8,
    right_origin_valid: u8,
    output: *mut f32,
    output_len: usize,
) -> i32 {
    let Some(kind) = version(kind) else {
        return 1;
    };
    if state.is_null()
        || raw.is_null()
        || output.is_null()
        || state_len != STATE_BYTES
        || raw_len != RAW_COUNT
        || output_len != kind.outputs()
        || !raw.is_aligned()
        || !output.is_aligned()
        || left_origin_valid > 1
        || right_origin_valid > 1
    {
        return 1;
    }
    let Some(state_end) = (state as usize).checked_add(state_len) else {
        return 1;
    };
    let Some(output_end) = (output as usize).checked_add(output_len * 4) else {
        return 1;
    };
    if (state as usize) < output_end && (output as usize) < state_end {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let mut memory = [0; STATE_BYTES];
        let mut values = [0.0; RAW_COUNT];
        std::ptr::copy_nonoverlapping(state, memory.as_mut_ptr(), STATE_BYTES);
        std::ptr::copy_nonoverlapping(raw, values.as_mut_ptr(), RAW_COUNT);
        let mut processor = EyePostprocessor::from_state(memory);
        let Ok(result) = processor.step(
            kind,
            &values,
            [left_origin_valid == 1, right_origin_valid == 1],
        ) else {
            return 2;
        };
        std::ptr::copy_nonoverlapping(processor.state().as_ptr(), state, STATE_BYTES);
        std::ptr::copy_nonoverlapping(result.as_ptr(), output, output_len);
        0
    }))
    .unwrap_or(3)
}
