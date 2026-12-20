//! Caller-owned ViveSR callback hubs and synchronous serving of a borrowed socket.
use crate::model::boundary;
use sranipal_runtime::callback_hub::CallbackHub;
use std::{
    collections::HashMap,
    ffi::c_void,
    io,
    os::fd::BorrowedFd,
    slice,
    sync::{Arc, Mutex, OnceLock},
};

#[derive(Default)]
struct Handles {
    last: u64,
    open: HashMap<u64, Arc<CallbackHub>>,
}

fn handles() -> &'static Mutex<Handles> {
    static HANDLES: OnceLock<Mutex<Handles>> = OnceLock::new();
    HANDLES.get_or_init(Default::default)
}

fn lookup(handle: u64) -> Result<Arc<CallbackHub>, i32> {
    handles()
        .lock()
        .map_err(|_| 3)?
        .open
        .get(&handle)
        .cloned()
        .ok_or(5)
}

#[repr(C)]
pub struct SrlCallbackField {
    data: *const u8,
    len: usize,
}

type Ready = unsafe extern "C" fn(*mut c_void) -> i32;

#[no_mangle]
pub extern "C" fn srl_callback_abi_version() -> u32 {
    1
}

/// # Safety
/// `out` must point to an aligned, writable u64.
#[no_mangle]
pub unsafe extern "C" fn srl_callback_create(kind: i32, out: *mut u64) -> i32 {
    boundary(|| {
        if out.is_null() || !out.is_aligned() {
            return Err(1);
        }
        let hub = CallbackHub::new(kind).map_err(|_| 1)?;
        let mut table = handles().lock().map_err(|_| 3)?;
        let handle = table.last.checked_add(1).ok_or(4)?;
        table.open.try_reserve(1).map_err(|_| 4)?;
        table.open.insert(handle, Arc::new(hub));
        table.last = handle;
        out.write(handle);
        Ok(())
    })
}

#[no_mangle]
pub extern "C" fn srl_callback_close(handle: u64) -> i32 {
    boundary(|| {
        let mut table = handles().lock().map_err(|_| 3)?;
        if let Some(hub) = table.open.remove(&handle) {
            hub.retire();
        }
        Ok(())
    })
}

#[no_mangle]
pub extern "C" fn srl_callback_invalidate(handle: u64) -> i32 {
    boundary(|| {
        lookup(handle)?.invalidate();
        Ok(())
    })
}

/// # Safety
/// The array and each nonempty byte span must cover the specified lengths
/// and stay readable and unchanged until return. No pointers are retained.
#[no_mangle]
pub unsafe extern "C" fn srl_callback_publish(
    handle: u64,
    fields: *const SrlCallbackField,
    count: usize,
) -> i32 {
    boundary(|| {
        let hub = lookup(handle)?;
        if !(3..=4).contains(&count) || fields.is_null() || !fields.is_aligned() {
            return Err(1);
        }
        (fields as usize)
            .checked_add(count * size_of::<SrlCallbackField>())
            .ok_or(1)?;
        let mut spans: [&[u8]; 4] = [&[]; 4];
        for (span, field) in spans.iter_mut().zip(slice::from_raw_parts(fields, count)) {
            if field.len != 0 {
                if field.data.is_null() || field.len > 320_000 {
                    return Err(1);
                }
                (field.data as usize).checked_add(field.len).ok_or(1)?;
                *span = slice::from_raw_parts(field.data, field.len);
            }
        }
        hub.publish(&spans[..count])
            .map_err(|error| match error.kind() {
                io::ErrorKind::InvalidInput => 1,
                io::ErrorKind::BrokenPipe => 5,
                _ => 3,
            })
    })
}

/// # Safety
/// `fd` must be an open, accepted stream socket kept alive for this call.
/// `ready`, if present, and its opaque data must remain callable through
/// return. Its invocation is synchronous on the serving thread, outside locks.
#[no_mangle]
pub unsafe extern "C" fn srl_callback_serve(
    handle: u64,
    fd: i32,
    ready: Option<Ready>,
    data: *mut c_void,
) -> i32 {
    boundary(|| {
        if fd < 0 {
            return Err(1);
        }
        let hub = lookup(handle)?;
        let stream = BorrowedFd::borrow_raw(fd);
        hub.serve_if(stream, || ready.is_none_or(|check| check(data) != 0))
            .map_err(|_| 6)
    })
}

#[cfg(test)]
mod tests;
