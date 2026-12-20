//! Small C boundary for staged Python/Rust migration. No retained raw pointers.
mod advanced_frequency;
mod calibration;
mod calibration_profile;
mod callback_hub;
mod control;
mod eye;
mod eye_clock;
mod eye_discovery;
mod eye_predictor;
mod eye_reconnect;
mod eye_sdk;
mod facial_discovery;
mod file_callback;
mod gaze;
mod hid;
mod hid_worker;
mod images;
mod inference;
mod master_transport;
mod master_wire;
mod model;
#[cfg(test)]
#[path = "../../../model_test_assets.rs"]
mod model_test_assets;
mod module_registry;
mod payload;
mod startup_metadata;
mod time_sync;
mod tracking;
mod usb;
mod usb_io;
mod uvc;
mod v4l2;
mod wire;
use sranipal_core::lip::{LipPostprocessor, Version, RAW_COUNT, STATE_BYTES};
use std::panic::{catch_unwind, AssertUnwindSafe};

fn version(value: u32) -> Option<Version> {
    match value {
        1 => Some(Version::V1),
        2 => Some(Version::V2),
        _ => None,
    }
}

#[no_mangle]
pub extern "C" fn srl_numeric_abi_version() -> u32 {
    1
}

/// Initialize a source-layout numerical state. Returns 0 or argument error 1.
///
/// # Safety
/// `state` must reference `state_len` writable bytes for the duration of this call.
#[no_mangle]
pub unsafe extern "C" fn srl_lip_initialize(kind: u32, state: *mut u8, state_len: usize) -> i32 {
    let Some(kind) = version(kind) else {
        return 1;
    };
    if state.is_null() || state_len != STATE_BYTES {
        return 1;
    }
    let processor = LipPostprocessor::new(kind);
    std::ptr::copy_nonoverlapping(processor.state().as_ptr(), state, STATE_BYTES);
    0
}

/// Process one raw vector, committing only after validated computation.
/// Status: 0 success; 1 invalid pointer/length/version; 2 invalid raw; 3 panic.
/// V1 reserves 28 floats but exposes only the first 27 through its SDK.
///
/// # Safety
/// All pointers must cover their specified lengths. Raw/output pointers must
/// be f32-aligned. State and output writable regions must not overlap. Buffers
/// must not be concurrently modified during this call. No pointer is retained.
#[no_mangle]
pub unsafe extern "C" fn srl_lip_step(
    kind: u32,
    state: *mut u8,
    state_len: usize,
    raw: *const f32,
    raw_len: usize,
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
        || output_len != kind.storage_outputs()
        || !raw.is_aligned()
        || !output.is_aligned()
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
        let mut processor = LipPostprocessor::from_state(kind, memory);
        if processor.step(&values).is_err() {
            return 2;
        }
        std::ptr::copy_nonoverlapping(processor.state().as_ptr(), state, STATE_BYTES);
        std::ptr::copy_nonoverlapping(processor.storage().as_ptr(), output, output_len);
        0
    }))
    .unwrap_or(3)
}
