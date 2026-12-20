//! Byte-buffer C boundary: gaze banks retain no pointer and commit atomically.
use sranipal_core::gaze::{GazeBank, STATE_BYTES, VERBOSE_BYTES};
use std::panic::{catch_unwind, AssertUnwindSafe};

/// Create a fresh disabled bank, seeded from the caller's shared factor.
/// Status 0 success, 1 pointer/length, 2 sensitivity, 3 caught panic.
///
/// # Safety
/// State must cover state_len writable bytes, without concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_gaze_initialize(
    state: *mut u8,
    state_len: usize,
    sensitivity: f64,
) -> i32 {
    if state.is_null() || state_len != STATE_BYTES {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let Ok(bank) = GazeBank::new(sensitivity) else {
            return 2;
        };
        std::ptr::copy_nonoverlapping(bank.state().as_ptr(), state, STATE_BYTES);
        0
    }))
    .unwrap_or(3)
}

/// Apply sensitivity to one bank; the caller updates its shared getter only
/// after success. One/NaN bypass while retaining the previous bank history.
/// Status 0 success, 1 pointer/length, 2 sensitivity, 3 caught panic.
///
/// # Safety
/// State must cover state_len initialized readable/writable bytes, without
/// concurrent access. No pointer is retained.
#[no_mangle]
pub unsafe extern "C" fn srl_gaze_set_sensitivity(
    state: *mut u8,
    state_len: usize,
    sensitivity: f64,
) -> i32 {
    if state.is_null() || state_len != STATE_BYTES {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let mut memory = [0; STATE_BYTES];
        std::ptr::copy_nonoverlapping(state, memory.as_mut_ptr(), STATE_BYTES);
        let mut bank = GazeBank::from_state(memory);
        if bank.set_sensitivity(sensitivity).is_err() {
            return 2;
        }
        std::ptr::copy_nonoverlapping(bank.state().as_ptr(), state, STATE_BYTES);
        0
    }))
    .unwrap_or(3)
}

/// Apply all eighteen scalar filters and copy a complete SDK Verbose record.
/// Status 0 success, 1 pointer/length/overlap, 2 input values/time, 3 caught panic.
///
/// # Safety
/// Buffers must cover their exact lengths. State/input must be initialized and
/// readable, state/output writable, with no concurrent access. Writable state
/// and output regions cannot overlap. Input may alias either and is copied
/// before writes. Byte buffers require no alignment; no pointer is retained.
#[no_mangle]
pub unsafe extern "C" fn srl_gaze_apply(
    state: *mut u8,
    state_len: usize,
    input: *const u8,
    input_len: usize,
    timestamp: f64,
    output: *mut u8,
    output_len: usize,
) -> i32 {
    if state.is_null()
        || input.is_null()
        || output.is_null()
        || state_len != STATE_BYTES
        || input_len != VERBOSE_BYTES
        || output_len != VERBOSE_BYTES
    {
        return 1;
    }
    let Some(state_end) = (state as usize).checked_add(state_len) else {
        return 1;
    };
    let Some(output_end) = (output as usize).checked_add(output_len) else {
        return 1;
    };
    if (state as usize) < output_end && (output as usize) < state_end {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let mut memory = [0; STATE_BYTES];
        let mut verbose = [0; VERBOSE_BYTES];
        std::ptr::copy_nonoverlapping(state, memory.as_mut_ptr(), STATE_BYTES);
        std::ptr::copy_nonoverlapping(input, verbose.as_mut_ptr(), VERBOSE_BYTES);
        let mut bank = GazeBank::from_state(memory);
        let Ok(result) = bank.apply(&verbose, timestamp) else {
            return 2;
        };
        std::ptr::copy_nonoverlapping(bank.state().as_ptr(), state, STATE_BYTES);
        std::ptr::copy_nonoverlapping(result.as_ptr(), output, VERBOSE_BYTES);
        0
    }))
    .unwrap_or(3)
}
