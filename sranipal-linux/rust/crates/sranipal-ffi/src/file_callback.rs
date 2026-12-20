//! Serve one file-backed SDK subscriber through a caller-owned socket.
use crate::model::boundary;
use sranipal_runtime::{
    callback_hub::{serve_file_callback, FileCallbackState},
    file_callback_frames::FileCallbackCursor,
};
use std::{
    ffi::{c_void, OsStr},
    io::ErrorKind,
    os::{fd::BorrowedFd, unix::ffi::OsStrExt},
    path::PathBuf,
    slice,
};

type State = unsafe extern "C" fn(*mut c_void, *mut u64) -> i32;

#[no_mangle]
pub extern "C" fn srl_file_callback_abi_version() -> u32 {
    1
}

/// # Safety
/// `dir` and any nonempty, aligned `versions` array must stay readable for the
/// indicated lengths. The caller owns an accepted stream and reserves its I/O
/// until return. The state function and its opaque data must be valid for
/// synchronous calls on this thread. No input is retained.
#[no_mangle]
pub unsafe extern "C" fn srl_file_callback_serve(
    fd: i32,
    dir: *const u8,
    len: usize,
    kind: i32,
    versions: *const i32,
    count: usize,
    state: Option<State>,
    data: *mut c_void,
) -> i32 {
    boundary(|| {
        let state = state.ok_or(1)?;
        if fd < 0
            || dir.is_null()
            || len == 0
            || len > isize::MAX as usize
            || (dir as usize).checked_add(len).is_none()
            || count > 2
            || (kind == 9 && count == 0)
        {
            return Err(1);
        }
        let raw = slice::from_raw_parts(dir, len);
        if raw.contains(&0) {
            return Err(1);
        }
        let versions = if count == 0 {
            &[]
        } else {
            if versions.is_null()
                || !versions.is_aligned()
                || (versions as usize)
                    .checked_add(count * size_of::<i32>())
                    .is_none()
            {
                return Err(1);
            }
            slice::from_raw_parts(versions, count)
        };
        if versions.iter().any(|version| !matches!(version, 1 | 2))
            || matches!(versions, [a, b] if a == b)
        {
            return Err(1);
        }
        let root = PathBuf::from(OsStr::from_bytes(raw));
        let mut cursor = FileCallbackCursor::new(root, kind, versions).map_err(|_| 1)?;
        let mut state_failed = false;
        let result = serve_file_callback(BorrowedFd::borrow_raw(fd), &mut cursor, || {
            let mut generation = 0;
            let status = state(data, &mut generation);
            let running = status == 2;
            let alive = match status {
                0 => false,
                1 | 2 => true,
                _ => {
                    state_failed = true;
                    false
                }
            };
            FileCallbackState {
                alive,
                running,
                generation,
            }
        });
        if state_failed {
            return Err(7);
        }
        result.map_err(|error| match error.kind() {
            ErrorKind::OutOfMemory => 4,
            _ => 6,
        })
    })
}

#[cfg(test)]
mod tests;
