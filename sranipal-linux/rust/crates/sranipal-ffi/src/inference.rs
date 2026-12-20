//! Tensor C ABI. Inputs are borrowed only during computation; output commits
//! after validation and computation succeed. No pointer or model is retained.
use sranipal_core::inference::{Error, ImageLayout, Operator, IMAGE_OUTPUTS};
use std::panic::{catch_unwind, AssertUnwindSafe};

fn status(error: Error) -> i32 {
    match error {
        Error::Shape | Error::Length => 1,
        Error::NonFinite => 2,
        Error::Allocation => 4,
    }
}

/// Kinds: 1 convolution, 2 pooling, 3 dense. See the migration header for
/// dimension order. relu is 0 or 1 and is allowed only for convolution/dense.
/// Status: 0 success, 1 arguments/bounds, 2 nonfinite, 3 panic, 4 allocation.
///
/// # Safety
/// All pointers must cover their specified element counts with initialized
/// readable inputs and writable output, aligned for their types, without
/// concurrent mutation. Empty weight/bias pointers may be null. Inputs can
/// alias output: all reads finish before output writes. No pointer is retained.
#[no_mangle]
pub unsafe extern "C" fn srl_inference_operator(
    kind: u32,
    dimensions: *const u32,
    dimension_count: usize,
    relu: u32,
    input: *const f32,
    input_len: usize,
    weight: *const f32,
    weight_len: usize,
    bias: *const f32,
    bias_len: usize,
    output: *mut f32,
    output_len: usize,
) -> i32 {
    let dims_needed = match kind {
        1 => 7,
        2 => 4,
        3 => 3,
        _ => return 1,
    };
    if dimensions.is_null()
        || !dimensions.is_aligned()
        || dimension_count != dims_needed
        || relu > 1
        || (kind == 2 && relu != 0)
    {
        return 1;
    }
    let mut dims = [0usize; 7];
    for (target, &value) in dims
        .iter_mut()
        .zip(std::slice::from_raw_parts(dimensions, dimension_count))
    {
        *target = value as usize;
    }
    let op = match kind {
        1 => Operator::Conv(dims),
        2 => Operator::Pool(dims[..4].try_into().unwrap()),
        _ => Operator::Dense(dims[..3].try_into().unwrap()),
    };
    let Ok(lengths) = op.lengths() else {
        return 1;
    };
    if lengths != [input_len, weight_len, bias_len, output_len]
        || input.is_null()
        || !input.is_aligned()
        || output.is_null()
        || !output.is_aligned()
        || (weight_len != 0 && (weight.is_null() || !weight.is_aligned()))
        || (bias_len != 0 && (bias.is_null() || !bias.is_aligned()))
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let result = {
            let input = std::slice::from_raw_parts(input, input_len);
            let weight = if weight_len == 0 {
                &[]
            } else {
                std::slice::from_raw_parts(weight, weight_len)
            };
            let bias = if bias_len == 0 {
                &[]
            } else {
                std::slice::from_raw_parts(bias, bias_len)
            };
            op.run(input, weight, bias, relu == 1)
        };
        match result {
            Ok(values) => {
                std::ptr::copy_nonoverlapping(values.as_ptr(), output, output_len);
                0
            }
            Err(error) => status(error),
        }
    }))
    .unwrap_or(3)
}

/// Layout 1: eye 100x200; layout 2: lip 400x800. Output: 20000 NCHW floats.
///
/// # Safety
/// Input covers input_len readable bytes; output covers output_len writable
/// aligned float32 elements. No concurrent mutation or retained pointers.
/// Input/output may overlap, since all input reads precede writes.
#[no_mangle]
pub unsafe extern "C" fn srl_inference_preprocess(
    layout: u32,
    input: *const u8,
    input_len: usize,
    output: *mut f32,
    output_len: usize,
) -> i32 {
    let layout = match layout {
        1 => ImageLayout::Eye,
        2 => ImageLayout::Lip,
        _ => return 1,
    };
    if input.is_null()
        || output.is_null()
        || !output.is_aligned()
        || input_len != 2 * layout.size() * layout.size()
        || output_len != IMAGE_OUTPUTS
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        match layout.preprocess(std::slice::from_raw_parts(input, input_len)) {
            Ok(values) => {
                std::ptr::copy_nonoverlapping(values.as_ptr(), output, output_len);
                0
            }
            Err(error) => status(error),
        }
    }))
    .unwrap_or(3)
}
