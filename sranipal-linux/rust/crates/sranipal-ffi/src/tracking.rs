//! Bounded byte-copy ABI. All inputs and retained output bytes are copied
//! before mutation, so input/output aliasing is supported.
use sranipal_core::tracking::{self, Conversion};
use std::panic::{catch_unwind, AssertUnwindSafe};

/// Convert a service, engine, HTC or SDK record, preserving unwritten bytes.
/// Status: 0 success, 1 pointer/length/kind, 2 improvement count, 3 panic.
///
/// # Safety
/// Input must cover input_len readable initialized bytes; output must cover
/// output_len readable/writable initialized bytes. No concurrent access or
/// retained pointers. Byte buffers need no alignment and may overlap.
#[no_mangle]
pub unsafe extern "C" fn srl_tracking_convert(
    kind: u32,
    input: *const u8,
    input_len: usize,
    clock_offset: i64,
    output: *mut u8,
    output_len: usize,
) -> i32 {
    let kind = match kind {
        1 => Conversion::EngineEye,
        2 => Conversion::EngineWearable,
        3 => Conversion::HtcCallback,
        4 => Conversion::SingleEye,
        5 => Conversion::Verbose,
        6 => Conversion::ServiceToSdk,
        7 => Conversion::Header,
        _ => return 1,
    };
    if input.is_null() || output.is_null() || (input_len, output_len) != kind.sizes() {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let mut source = [0; 252];
        let mut result = [0; 460];
        std::ptr::copy_nonoverlapping(input, source.as_mut_ptr(), input_len);
        std::ptr::copy_nonoverlapping(output, result.as_mut_ptr(), output_len);
        if kind
            .convert(
                &source[..input_len],
                &mut result[..output_len],
                clock_offset,
            )
            .is_err()
        {
            return 2;
        }
        std::ptr::copy_nonoverlapping(result.as_ptr(), output, output_len);
        0
    }))
    .unwrap_or(3)
}

#[no_mangle]
pub extern "C" fn srl_clock_adjust(timestamp: u64, offset: i64) -> u64 {
    tracking::adjusted_timestamp(timestamp, offset)
}

#[no_mangle]
pub extern "C" fn srl_clock_timestamp_ms(timestamp: u64) -> u32 {
    tracking::htc_timestamp_ms(timestamp)
}

/// Return the low word in bits 0..31 and high word in bits 32..63.
#[no_mangle]
pub extern "C" fn srl_clock_encode(value: i64) -> u64 {
    let (low, high) = tracking::encode_clock_words(value);
    u64::from(low) | (u64::from(high) << 32)
}

/// Return UINT64_MAX for invalid words, otherwise a value smaller than 2^40.
#[no_mangle]
pub extern "C" fn srl_clock_decode(low: u32, high: u32) -> u64 {
    if low > 0xfffff || high > 0xfffff {
        u64::MAX
    } else {
        tracking::decode_clock_words(low, high)
    }
}

#[no_mangle]
pub extern "C" fn srl_linux_sdk_clock(nanoseconds: u64) -> u64 {
    tracking::linux_sdk_clock(nanoseconds)
}
