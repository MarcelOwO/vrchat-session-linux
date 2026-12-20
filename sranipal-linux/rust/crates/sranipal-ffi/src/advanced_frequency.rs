//! Load and save the per-tracker gaze-rate file through the staged Python runtime.
use sranipal_core::advanced_frequency;
use std::{
    ffi::{c_char, CStr, OsStr},
    io,
    os::unix::ffi::OsStrExt,
    panic::catch_unwind,
    path::Path,
};

fn file_status(error: io::Error) -> i32 {
    if let Some(errno) = error.raw_os_error() {
        return -errno;
    }
    match error.kind() {
        io::ErrorKind::InvalidData => 2,
        io::ErrorKind::InvalidInput => 3,
        _ => -5, // EIO
    }
}

/// # Safety
/// Path must be a NUL-terminated Linux pathname. The aligned output is writable,
/// disjoint from the path and valid until return. Only success modifies it.
#[no_mangle]
pub unsafe extern "C" fn srl_frequency_load(path: *const c_char, hz: *mut u32) -> i32 {
    if path.is_null() || hz.is_null() || !hz.is_aligned() {
        return 4;
    }
    catch_unwind(|| {
        let path = Path::new(OsStr::from_bytes(CStr::from_ptr(path).to_bytes()));
        match advanced_frequency::load(path) {
            Ok(Some(value)) => {
                hz.write(value);
                0
            }
            Ok(None) => 1,
            Err(error) => file_status(error),
        }
    })
    .unwrap_or(5)
}

/// # Safety
/// Path must be a readable NUL-terminated Linux pathname for this call.
#[no_mangle]
pub unsafe extern "C" fn srl_frequency_save(path: *const c_char, hz: u32) -> i32 {
    if path.is_null() {
        return 4;
    }
    catch_unwind(|| {
        let path = Path::new(OsStr::from_bytes(CStr::from_ptr(path).to_bytes()));
        advanced_frequency::save(path, hz).map_or_else(file_status, |()| 0)
    })
    .unwrap_or(5)
}
