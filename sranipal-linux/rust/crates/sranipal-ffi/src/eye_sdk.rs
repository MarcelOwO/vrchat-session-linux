//! Convert a measured SDK eye frame and a synchronized v2 expression result
//! into a complete SDK frame. Snapshot both inputs before writing the output.
use sranipal_core::eye_sdk::{project_expressions, FRAME_BYTES};
use std::panic::{catch_unwind, AssertUnwindSafe};

/// # Safety
/// Input pointers must designate initialized data of their specified lengths.
/// Output must cover `output_len` writable bytes and may overlap either input.
/// The float array must be aligned. No pointer is retained and the buffers
/// must not be accessed concurrently while this function is writing them.
#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn srl_eye_project_expressions(
    measured: *const u8,
    measured_len: usize,
    sequence: i32,
    timestamp: i32,
    left_origin_valid: u8,
    right_origin_valid: u8,
    processed: *const f32,
    processed_count: usize,
    output: *mut u8,
    output_len: usize,
) -> i32 {
    const VALUES: usize = 30;
    if measured_len != FRAME_BYTES
        || output_len != FRAME_BYTES
        || processed_count != VALUES
        || left_origin_valid > 1
        || right_origin_valid > 1
        || measured.is_null()
        || output.is_null()
        || processed.is_null()
        || !processed.is_aligned()
        || (measured as usize).checked_add(FRAME_BYTES).is_none()
        || (output as usize).checked_add(FRAME_BYTES).is_none()
        || (processed as usize)
            .checked_add(VALUES * size_of::<f32>())
            .is_none()
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let mut frame = [0; FRAME_BYTES];
        let mut values = [0.; VALUES];
        std::ptr::copy_nonoverlapping(measured, frame.as_mut_ptr(), FRAME_BYTES);
        std::ptr::copy_nonoverlapping(processed, values.as_mut_ptr(), VALUES);
        match project_expressions(
            &frame,
            sequence,
            timestamp,
            left_origin_valid != 0,
            right_origin_valid != 0,
            &values,
        ) {
            Ok(result) => {
                std::ptr::copy_nonoverlapping(result.as_ptr(), output, FRAME_BYTES);
                0
            }
            Err(_) => 2,
        }
    }))
    .unwrap_or(3)
}
