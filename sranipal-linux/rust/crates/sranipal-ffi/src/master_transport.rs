//! Accepted ViveSR request/reply sockets. The original descriptor remains caller-owned.
use crate::model::boundary;
use sranipal_runtime::master_transport::{serve_alive, MasterPeer, MAX_BODY};
use std::{
    collections::HashMap,
    io::{self, ErrorKind},
    ops::Range,
    os::fd::BorrowedFd,
    slice,
    sync::{Arc, LazyLock, Mutex},
    time::Duration,
};

#[repr(C)]
pub struct SrlMasterPacket {
    data: *const u8,
    len: usize,
}

struct Peer {
    socket: MasterPeer,
    // The borrowed request must not also be supplied as storage in a mutating call.
    request: Range<usize>,
}

mod announcement;
mod listener;

// One sequence prevents a listener ID from accidentally naming a connected peer.
static LAST_HANDLE: Mutex<u64> = Mutex::new(0);
struct Handles<T>(Mutex<HashMap<u64, Arc<T>>>);

impl<T> Handles<T> {
    fn new() -> Self {
        Self(Mutex::new(HashMap::new()))
    }

    fn insert(&self, value: T) -> Result<u64, i32> {
        self.insert_shared(Arc::new(value))
    }

    fn insert_shared(&self, value: Arc<T>) -> Result<u64, i32> {
        let mut table = self.0.lock().map_err(|_| 3)?;
        table.try_reserve(1).map_err(|_| 4)?;
        let mut last = LAST_HANDLE.lock().map_err(|_| 3)?;
        let handle = last.checked_add(1).ok_or(4)?;
        *last = handle;
        table.insert(handle, value);
        Ok(handle)
    }

    fn get(&self, handle: u64) -> Result<Arc<T>, i32> {
        self.0.lock().map_err(|_| 3)?.get(&handle).cloned().ok_or(5)
    }

    fn remove(&self, handle: u64) -> Result<Option<Arc<T>>, i32> {
        Ok(self.0.lock().map_err(|_| 3)?.remove(&handle))
    }
}

static PEERS: LazyLock<Handles<Mutex<Peer>>> = LazyLock::new(Handles::new);

fn timeout(ns: i64) -> Result<Option<Duration>, i32> {
    match ns {
        -1 => Ok(None),
        0.. => Ok(Some(Duration::from_nanos(ns as u64))),
        _ => Err(1),
    }
}

fn io_status(error: io::Error) -> i32 {
    match error.kind() {
        ErrorKind::InvalidInput => 1,
        ErrorKind::OutOfMemory => 4,
        ErrorKind::InvalidData => 6,
        ErrorKind::TimedOut => 7,
        ErrorKind::UnexpectedEof => 9,
        ErrorKind::WouldBlock => 10,
        _ => error
            .raw_os_error()
            .filter(|errno| *errno > 0)
            .map_or(8, |errno| -errno),
    }
}

fn span(start: usize, len: usize) -> Result<Range<usize>, i32> {
    Ok(start..start.checked_add(len).ok_or(1)?)
}

fn overlaps(a: &Range<usize>, b: &Range<usize>) -> bool {
    !a.is_empty() && !b.is_empty() && a.start < b.end && b.start < a.end
}

#[no_mangle]
pub extern "C" fn srl_master_transport_abi_version() -> u32 {
    1
}

/// Complete the handshake and acquire a private descriptor for an accepted socket.
///
/// # Safety
/// fd must identify an open stream throughout this call. out must be aligned
/// and writable for a u64. The caller serializes stream I/O with this session.
#[no_mangle]
pub unsafe extern "C" fn srl_master_peer_open(fd: i32, timeout_ns: i64, out: *mut u64) -> i32 {
    boundary(|| {
        if fd < 0 || out.is_null() || !out.is_aligned() {
            return Err(1);
        }
        let socket = MasterPeer::accept(BorrowedFd::borrow_raw(fd), timeout(timeout_ns)?)
            .map_err(io_status)?;
        let handle = PEERS.insert(Mutex::new(Peer {
            socket,
            request: 0..0,
        }))?;
        out.write(handle);
        Ok(())
    })
}

/// # Safety
/// out must be aligned and writable for one packet outside any borrowed
/// request. The caller must finish reading each returned immutable range
/// before another operation on this handle, including close.
#[no_mangle]
pub unsafe extern "C" fn srl_master_peer_next(handle: u64, out: *mut SrlMasterPacket) -> i32 {
    boundary(|| {
        if out.is_null() || !out.is_aligned() {
            return Err(1);
        }
        let peer = PEERS.get(handle)?;
        let mut peer = peer.lock().map_err(|_| 3)?;
        if overlaps(
            &peer.request,
            &span(out as usize, size_of::<SrlMasterPacket>())?,
        ) {
            return Err(1);
        }
        let request = peer.socket.read_request().map_err(io_status)?.ok_or(2)?;
        let packet = SrlMasterPacket {
            data: request.as_ptr(),
            len: request.len(),
        };
        peer.request = span(packet.data as usize, packet.len)?;
        out.write(packet);
        Ok(())
    })
}

/// # Safety
/// data must cover len readable, initialized bytes disjoint from borrowed
/// request memory and remain immutable for the duration of this call.
#[no_mangle]
pub unsafe extern "C" fn srl_master_peer_reply(handle: u64, data: *const u8, len: usize) -> i32 {
    boundary(|| {
        if len > MAX_BODY || (data.is_null() && len > 0) {
            return Err(1);
        }
        let peer = PEERS.get(handle)?;
        let mut peer = peer.lock().map_err(|_| 3)?;
        if overlaps(&span(data as usize, len)?, &peer.request) {
            return Err(1);
        }
        let reply = if len == 0 {
            &[]
        } else {
            slice::from_raw_parts(data, len)
        };
        peer.socket.reply(reply).map_err(io_status)?;
        peer.request = 0..0;
        Ok(())
    })
}

/// Drop the accepted peer's private descriptor, leaving the original open.
#[no_mangle]
pub extern "C" fn srl_master_peer_close(handle: u64) -> i32 {
    boundary(|| {
        PEERS.remove(handle)?;
        Ok(())
    })
}

/// # Safety
/// fd must identify an open accepted stream for the duration of the call.
/// The caller must serialize stream I/O. Shutdown on the original descriptor
/// may be used concurrently to interrupt a blocked operation.
#[no_mangle]
pub unsafe extern "C" fn srl_master_serve_alive(fd: i32, timeout_ns: i64) -> i32 {
    boundary(|| {
        if fd < 0 {
            return Err(1);
        }
        serve_alive(BorrowedFd::borrow_raw(fd), timeout(timeout_ns)?).map_err(io_status)
    })
}

#[cfg(test)]
mod tests;
