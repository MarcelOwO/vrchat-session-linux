//! Integer handles own models, never caller memory. Stale handles are rejected.
use sranipal_core::model::{Error, Kind, Model, MAX_GRAPH_BYTES, MAX_PARAMETER_BYTES};
use std::{
    collections::HashMap,
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{Arc, Mutex, OnceLock},
};
#[derive(Default)]
struct Registry {
    last: u64,
    models: HashMap<u64, Arc<Mutex<Model>>>,
}
static MODELS: OnceLock<Mutex<Registry>> = OnceLock::new();
fn registry() -> &'static Mutex<Registry> {
    MODELS.get_or_init(|| Mutex::new(Registry::default()))
}
fn lookup(handle: u64) -> Result<Arc<Mutex<Model>>, i32> {
    registry()
        .lock()
        .map_err(|_| 3)?
        .models
        .get(&handle)
        .cloned()
        .ok_or(5)
}
pub(super) fn status(error: Error) -> i32 {
    match error {
        Error::Length => 1,
        Error::NonFinite => 2,
        Error::Allocation => 4,
        Error::Identity => 6,
        Error::Graph | Error::Parameters => 7,
    }
}
pub(super) fn boundary(f: impl FnOnce() -> Result<(), i32>) -> i32 {
    catch_unwind(AssertUnwindSafe(f)).map_or(3, |r| r.err().unwrap_or(0))
}
/// Load one exact shipped model (kind 1 eye, 2 lip). Copies parsed weights into
/// Rust-owned memory. Graph and parameter bytes are not retained.
/// # Safety
/// Inputs must cover the stated byte lengths and remain readable and unchanged
/// for this call. Handle must cover one writable aligned u64. It may alias the
/// input buffers: all input reads finish before the handle is written.
#[no_mangle]
pub unsafe extern "C" fn srl_model_create(
    kind: u32,
    graph: *const u8,
    graph_len: usize,
    params: *const u8,
    params_len: usize,
    handle: *mut u64,
) -> i32 {
    let kind = match kind {
        1 => Kind::Eye,
        2 => Kind::Lip,
        _ => return 1,
    };
    if graph.is_null()
        || params.is_null()
        || handle.is_null()
        || !handle.is_aligned()
        || graph_len > MAX_GRAPH_BYTES
        || params_len > MAX_PARAMETER_BYTES
    {
        return 1;
    }
    boundary(|| {
        let model = Model::load(
            kind,
            std::slice::from_raw_parts(graph, graph_len),
            std::slice::from_raw_parts(params, params_len),
        )
        .map_err(status)?;
        let mut registry = registry().lock().map_err(|_| 3)?;
        let id = registry.last.checked_add(1).ok_or(4)?;
        registry.models.try_reserve(1).map_err(|_| 4)?;
        registry.models.insert(id, Arc::new(Mutex::new(model)));
        registry.last = id;
        handle.write(id);
        Ok(())
    })
}
/// Close a model; subsequent calls reject the handle. A call that has already
/// acquired the model may finish. Handles are never reused.
#[no_mangle]
pub extern "C" fn srl_model_close(handle: u64) -> i32 {
    boundary(|| {
        registry()
            .lock()
            .map_err(|_| 3)?
            .models
            .remove(&handle)
            .map(|_| ())
            .ok_or(5)
    })
}
/// Return eight u64 fields documented in the C header.
/// # Safety
/// Output must cover eight aligned writable u64s without concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_model_info(handle: u64, output: *mut u64, len: usize) -> i32 {
    if output.is_null() || !output.is_aligned() || len != 8 {
        return 1;
    }
    boundary(|| {
        let owner = lookup(handle)?;
        let model = owner.lock().map_err(|_| 3)?;
        std::ptr::copy_nonoverlapping(model.info().as_ptr(), output, 8);
        Ok(())
    })
}
/// Run a prepared NCHW tensor. Calls on the same handle serialize.
/// # Safety
/// Input/output must cover initialized readable/writable aligned f32 elements
/// with no concurrent mutation. They may overlap. No pointer is retained.
/// Failed calls never write output. A valid later run can recover from a
/// rejected numerical input; a caught panic permanently poisons that handle.
#[no_mangle]
pub unsafe extern "C" fn srl_model_run(
    handle: u64,
    input: *const f32,
    len: usize,
    output: *mut f32,
    out_len: usize,
) -> i32 {
    if input.is_null()
        || !input.is_aligned()
        || output.is_null()
        || !output.is_aligned()
        || len != 20000
    {
        return 1;
    }
    boundary(|| {
        let owner = lookup(handle)?;
        let mut model = owner.lock().map_err(|_| 3)?;
        if out_len != model.kind().outputs() {
            return Err(1);
        }
        let values = model
            .run(std::slice::from_raw_parts(input, len))
            .map_err(status)?;
        std::ptr::copy_nonoverlapping(values.as_ptr(), output, out_len);
        Ok(())
    })
}
/// Preprocess packed grayscale and run the model in a single call.
/// # Safety
/// Input covers len readable bytes; output covers out_len writable aligned
/// f32 elements. No concurrent mutation; aliasing is allowed; nothing retained.
#[no_mangle]
pub unsafe extern "C" fn srl_model_image(
    handle: u64,
    input: *const u8,
    len: usize,
    output: *mut f32,
    out_len: usize,
) -> i32 {
    if input.is_null() || output.is_null() || !output.is_aligned() {
        return 1;
    }
    boundary(|| {
        let owner = lookup(handle)?;
        let mut model = owner.lock().map_err(|_| 3)?;
        if out_len != model.kind().outputs() || len != 2 * model.kind().layout().size().pow(2) {
            return Err(1);
        }
        let values = model
            .image(std::slice::from_raw_parts(input, len))
            .map_err(status)?;
        std::ptr::copy_nonoverlapping(values.as_ptr(), output, out_len);
        Ok(())
    })
}
