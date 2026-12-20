//! Independent owner for a loopback SDK endpoint and its accepted sockets.
use super::{boundary, io_status, overlaps, span, Handles};
use sranipal_runtime::master_listener::MasterListener;
use std::{os::fd::IntoRawFd, sync::LazyLock};

static LISTENERS: LazyLock<Handles<MasterListener>> = LazyLock::new(Handles::new);

fn validate_outputs<A, B>(a: *mut A, b: *mut B) -> Result<(), i32> {
    if a.is_null()
        || b.is_null()
        || !a.is_aligned()
        || !b.is_aligned()
        || overlaps(
            &span(a as usize, size_of::<A>())?,
            &span(b as usize, size_of::<B>())?,
        )
    {
        return Err(1);
    }
    Ok(())
}

#[no_mangle]
pub extern "C" fn srl_master_listener_abi_version() -> u32 {
    1
}

/// # Safety
/// Both outputs must be writable, aligned, and disjoint. No pointers retained.
#[no_mangle]
pub unsafe extern "C" fn srl_master_listener_bind(
    port: u16,
    backlog: i32,
    handle: *mut u64,
    bound_port: *mut u16,
) -> i32 {
    boundary(|| {
        validate_outputs(handle, bound_port)?;
        let listener = MasterListener::bind(port, backlog).map_err(io_status)?;
        let port = listener.port();
        let id = LISTENERS.insert(listener)?;
        handle.write(id);
        bound_port.write(port);
        Ok(())
    })
}

/// # Safety
/// Both outputs must be writable, aligned, and disjoint. On success the
/// caller takes ownership of fd and must later release its cancellation token.
#[no_mangle]
pub unsafe extern "C" fn srl_master_listener_accept(
    handle: u64,
    token: *mut u64,
    fd: *mut i32,
) -> i32 {
    boundary(|| {
        validate_outputs(token, fd)?;
        let listener = LISTENERS.get(handle)?;
        let (id, socket) = listener.accept().map_err(io_status)?.ok_or(2)?;
        token.write(id);
        fd.write(socket.into_raw_fd());
        Ok(())
    })
}

/// Discard the listener's cancellation descriptor for a finished handler.
#[no_mangle]
pub extern "C" fn srl_master_listener_release(handle: u64, token: u64) -> i32 {
    boundary(|| {
        LISTENERS.get(handle)?.release(token);
        Ok(())
    })
}

/// Interrupt accepts and active sockets, idempotently while the handle exists.
#[no_mangle]
pub extern "C" fn srl_master_listener_stop(handle: u64) -> i32 {
    boundary(|| {
        LISTENERS.get(handle)?.stop();
        Ok(())
    })
}

/// Remove a listener from the registry. Wake any call using an earlier reference.
#[no_mangle]
pub extern "C" fn srl_master_listener_close(handle: u64) -> i32 {
    boundary(|| {
        if let Some(listener) = LISTENERS.remove(handle)? {
            listener.stop();
        }
        Ok(())
    })
}

#[cfg(test)]
mod tests;
