//! One Rust-owned model, image cache and independent v1/v2 histories per handle.
use crate::model::boundary;
use sranipal_core::{
    eye::STATE_BYTES,
    gaze::VERBOSE_BYTES,
    model::{MAX_GRAPH_BYTES, MAX_PARAMETER_BYTES},
};
use sranipal_runtime::{
    eye_processing::{EyeBypass, EyeProcessor, IMAGE_BYTES, IMAGE_PAYLOAD_BYTES},
    Error,
};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex, OnceLock},
};

const RESULT_BYTES: usize = IMAGE_PAYLOAD_BYTES + 5 * 4 + STATE_BYTES;
#[derive(Default)]
struct Registry {
    last: u64,
    entries: HashMap<u64, Arc<Mutex<EyeProcessor>>>,
}
fn registry() -> &'static Mutex<Registry> {
    static PREDICTORS: OnceLock<Mutex<Registry>> = OnceLock::new();
    PREDICTORS.get_or_init(Default::default)
}
fn lookup(handle: u64) -> Result<Arc<Mutex<EyeProcessor>>, i32> {
    registry()
        .lock()
        .map_err(|_| 3)?
        .entries
        .get(&handle)
        .cloned()
        .ok_or(5)
}
fn status(error: Error) -> i32 {
    match error {
        Error::Model(e) => crate::model::status(e),
        _ => 2,
    }
}

#[no_mangle]
pub extern "C" fn srl_eye_predictor_abi_version() -> u32 {
    1
}

/// # Safety
/// Inputs must cover the advertised byte lengths. `out` must be aligned and
/// writable. The caller must prevent concurrent modification of all buffers.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_predictor_create(
    graph: *const u8,
    graph_len: usize,
    params: *const u8,
    params_len: usize,
    out: *mut u64,
) -> i32 {
    if graph.is_null()
        || params.is_null()
        || out.is_null()
        || !out.is_aligned()
        || graph_len > MAX_GRAPH_BYTES
        || params_len > MAX_PARAMETER_BYTES
    {
        return 1;
    }
    boundary(|| {
        let predictor = EyeProcessor::from_assets(
            std::slice::from_raw_parts(graph, graph_len),
            std::slice::from_raw_parts(params, params_len),
        )
        .map_err(status)?;
        let mut table = registry().lock().map_err(|_| 3)?;
        let id = table.last.checked_add(1).ok_or(4)?;
        table.entries.try_reserve(1).map_err(|_| 4)?;
        table.entries.insert(id, Arc::new(Mutex::new(predictor)));
        table.last = id;
        out.write(id);
        Ok(())
    })
}

#[no_mangle]
pub extern "C" fn srl_eye_predictor_close(handle: u64) -> i32 {
    boundary(|| {
        let owner = registry()
            .lock()
            .map_err(|_| 3)?
            .entries
            .remove(&handle)
            .ok_or(5)?;
        drop(owner);
        Ok(())
    })
}

/// # Safety
/// All pointers must cover their reported byte lengths until the call returns.
/// Inputs remain immutable until consumed. Output must be writable and free of
/// concurrent accesses. Inputs may overlap output; none are retained.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_predictor_process(
    handle: u64,
    verbose: *const u8,
    verbose_len: usize,
    sequence: i32,
    timestamp: i32,
    image: *const u8,
    image_len: usize,
    flags: u32,
    out: *mut u8,
    out_len: usize,
) -> i32 {
    if verbose.is_null()
        || verbose_len != VERBOSE_BYTES
        || out.is_null()
        || out_len != RESULT_BYTES
        || flags & !7 != 0
        || (image.is_null() && image_len != 0)
        || (!image.is_null() && image_len != IMAGE_BYTES)
    {
        return 1;
    }
    boundary(|| {
        let owner = lookup(handle)?;
        let mut model = owner.lock().map_err(|_| 3)?;
        let measured = &*verbose.cast::<[u8; VERBOSE_BYTES]>();
        let image = (!image.is_null()).then(|| std::slice::from_raw_parts(image, image_len));
        let sample = model
            .process_with_raw(
                measured,
                sequence,
                timestamp,
                image,
                EyeBypass {
                    legacy: flags & 1 != 0,
                    v2: flags & 2 != 0,
                },
                flags & 4 != 0,
            )
            .map_err(status)?;
        let bytes = std::slice::from_raw_parts_mut(out, RESULT_BYTES);
        let (payload, diagnostic) = bytes.split_at_mut(IMAGE_PAYLOAD_BYTES);
        payload.copy_from_slice(sample.payload());
        let (raw, state) = diagnostic.split_at_mut(5 * 4);
        for (dest, v) in raw
            .as_chunks_mut::<4>()
            .0
            .iter_mut()
            .zip(sample.raw.unwrap_or([0.; 5]))
        {
            dest.copy_from_slice(&v.to_le_bytes());
        }
        state.copy_from_slice(model.modern_state());
        Ok(())
    })
}

/// Supply the shared raw input to hosted modules enabled during publication.
/// # Safety
/// The pixel bytes must be readable and immutable until consumed. `raw` must
/// cover five aligned writable floats. Input and output may overlap. Buffers
/// must not be concurrently modified during this call.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_predictor_infer(
    handle: u64,
    image: *const u8,
    image_len: usize,
    raw: *mut f32,
    raw_len: usize,
) -> i32 {
    if raw.is_null()
        || !raw.is_aligned()
        || raw_len != 5
        || (image.is_null() && image_len != 0)
        || (!image.is_null() && image_len != IMAGE_BYTES)
    {
        return 1;
    }
    boundary(|| {
        let owner = lookup(handle)?;
        let mut model = owner.lock().map_err(|_| 3)?;
        let image = (!image.is_null()).then(|| std::slice::from_raw_parts(image, image_len));
        let values = model.infer_image(image).map_err(status)?;
        std::ptr::copy_nonoverlapping(values.as_ptr(), raw, values.len());
        Ok(())
    })
}

/// # Safety
/// `out` must cover two aligned writable u64s without concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_predictor_stats(handle: u64, out: *mut u64, len: usize) -> i32 {
    if out.is_null() || !out.is_aligned() || len != 2 {
        return 1;
    }
    boundary(|| {
        let owner = lookup(handle)?;
        let model = owner.lock().map_err(|_| 3)?;
        std::ptr::copy_nonoverlapping([model.model_runs(), model.cache_hits()].as_ptr(), out, 2);
        Ok(())
    })
}

#[cfg(test)]
mod tests;
