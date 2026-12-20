//! C ownership boundary for the host calibration transaction. No retained C pointers.
use sranipal_core::calibration::{status, Error, Operation, Outcome, Session};
use std::{
    cell::RefCell,
    collections::HashMap,
    mem::size_of,
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{Mutex, OnceLock},
};

#[derive(Default)]
struct Registry {
    last: u64,
    sessions: HashMap<u64, Session>,
}

fn registry() -> &'static Mutex<Registry> {
    static REGISTRY: OnceLock<Mutex<Registry>> = OnceLock::new();
    REGISTRY.get_or_init(Default::default)
}

thread_local! {
    static LAST_ERROR: RefCell<String> = const { RefCell::new(String::new()) };
}

enum Failure {
    Abi(i32),
    Transaction(Error),
}

impl From<Error> for Failure {
    fn from(error: Error) -> Self {
        Self::Transaction(error)
    }
}

type Result<T> = std::result::Result<T, Failure>;

fn domain_status(error: &Error) -> i32 {
    match error {
        Error::InvalidTimeout | Error::InvalidTime | Error::InvalidCommand => 10,
        Error::Unavailable(..) => 11,
        Error::NoPending => 12,
        Error::Unrelated => 13,
        Error::Expired => 14,
        Error::InvalidBody(_) => 15,
        Error::InvalidRead(_) => 16,
        Error::FailedRead(_) => 17,
        Error::NoMatchingReply => 18,
        Error::ReconcilePending => 19,
    }
}

fn boundary(f: impl FnOnce() -> Result<()>) -> i32 {
    catch_unwind(AssertUnwindSafe(|| match f() {
        Ok(()) => 0,
        Err(Failure::Abi(code)) => code,
        Err(Failure::Transaction(err)) => {
            LAST_ERROR.with(|detail| *detail.borrow_mut() = err.to_string());
            domain_status(&err)
        }
    }))
    .unwrap_or(3)
}

fn with_session<T>(id: u64, f: impl FnOnce(&mut Session) -> Result<T>) -> Result<T> {
    let mut registry = registry().lock().map_err(|_| Failure::Abi(3))?;
    f(registry.sessions.get_mut(&id).ok_or(Failure::Abi(4))?)
}

fn flag(raw: u32) -> Result<bool> {
    match raw {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Failure::Abi(1)),
    }
}

fn operation(raw: u32) -> Result<Operation> {
    Operation::try_from(raw).map_err(|_| Failure::Abi(1))
}

fn valid_out<T>(ptr: *mut T) -> Result<()> {
    if ptr.is_null() || !ptr.is_aligned() || (ptr as usize).checked_add(size_of::<T>()).is_none() {
        Err(Failure::Abi(1))
    } else {
        Ok(())
    }
}

unsafe fn input<'a>(raw: *const u8, len: usize) -> Result<&'a [u8]> {
    if len == 0 {
        return Ok(&[]);
    }
    if raw.is_null() || len > isize::MAX as usize || (raw as usize).checked_add(len).is_none() {
        return Err(Failure::Abi(1));
    }
    Ok(std::slice::from_raw_parts(raw, len))
}

fn valid_buffer<T>(data: *mut u8, cap: usize, meta: *mut T) -> Result<()> {
    valid_out(meta)?;
    if cap > 0 {
        let end = (data as usize).checked_add(cap).ok_or(Failure::Abi(1))?;
        if data.is_null()
            || cap > isize::MAX as usize
            || ((data as usize) < meta as usize + size_of::<T>() && (meta as usize) < end)
        {
            return Err(Failure::Abi(1));
        }
    }
    Ok(())
}

// Call only after valid_buffer and after filling result length metadata.
unsafe fn copy(data: *mut u8, cap: usize, bytes: &[u8]) -> Result<()> {
    if cap < bytes.len() {
        return Err(Failure::Abi(2));
    }
    if !bytes.is_empty() {
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), data, bytes.len());
    }
    Ok(())
}

#[repr(C)]
#[derive(Default)]
pub struct Snapshot {
    generation: u64,
    deadline: f64,
    state: u32,
    next_id: u32,
    has_last_reply: u32,
    operation: u32,
    previous_state: u32,
    message_id: u32,
    opcode: u32,
}

#[repr(C)]
pub struct Decoded {
    kind: u32,
    value: u32,
}

#[repr(C)]
pub struct ReplyInfo {
    length: usize,
    completed: u32,
    status: u32,
}

/// # Safety
/// `out` must point to a writable, aligned handle.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_create(timeout: f64, out: *mut u64) -> i32 {
    boundary(|| {
        valid_out(out)?;
        let session = Session::new(timeout)?;
        let mut registry = registry().lock().map_err(|_| Failure::Abi(3))?;
        let id = registry.last.checked_add(1).ok_or(Failure::Abi(5))?;
        registry
            .sessions
            .try_reserve(1)
            .map_err(|_| Failure::Abi(5))?;
        registry.sessions.insert(id, session);
        registry.last = id;
        out.write(id);
        Ok(())
    })
}

#[no_mangle]
pub extern "C" fn srl_calibration_close(id: u64) -> i32 {
    boundary(|| {
        registry()
            .lock()
            .map_err(|_| Failure::Abi(3))?
            .sessions
            .remove(&id);
        Ok(())
    })
}

/// # Safety
/// `out` must point to an aligned, writable snapshot struct.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_snapshot(id: u64, out: *mut Snapshot) -> i32 {
    boundary(|| {
        valid_out(out)?;
        with_session(id, |s| {
            let mut snapshot = Snapshot {
                generation: s.generation(),
                state: s.state() as u32,
                next_id: s.next_id(),
                has_last_reply: s.last_reply().is_some() as u32,
                ..Default::default()
            };
            if let Some(p) = s.pending() {
                snapshot.operation = p.operation as u32;
                snapshot.previous_state = p.previous_state as u32;
                snapshot.message_id = p.message_id;
                snapshot.opcode = p.opcode;
                snapshot.deadline = p.deadline;
            }
            out.write(snapshot);
            Ok(())
        })
    })
}

/// # Safety
/// `next_id` must point to a writable, aligned uint32.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_candidate(id: u64, op: u32, next_id: *mut u32) -> i32 {
    boundary(|| {
        valid_out(next_id)?;
        with_session(id, |s| {
            s.check(operation(op)?)?;
            next_id.write(s.next_id());
            Ok(())
        })
    })
}

/// # Safety
/// `raw` must cover `len` readable bytes for this call.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_begin(
    id: u64,
    op: u32,
    opcode: u32,
    message_id: u32,
    automatic: u32,
    raw: *const u8,
    len: usize,
    now: f64,
) -> i32 {
    boundary(|| {
        let bytes = input(raw, len)?;
        let automatic = flag(automatic)?;
        let op = operation(op)?;
        with_session(id, |s| {
            if automatic && s.next_id() != message_id {
                return Err(Error::InvalidCommand.into());
            }
            s.begin(op, opcode, (!automatic).then_some(message_id), bytes, now)?;
            Ok(())
        })
    })
}

/// # Safety
/// `raw` must cover `len` readable bytes and `out` must point to a separate,
/// writable, aligned result. No output buffer sizing occurs on this mutating call.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_accept(
    id: u64,
    message_id: u32,
    opcode: u32,
    status: u32,
    raw: *const u8,
    len: usize,
    now: f64,
    out: *mut Decoded,
) -> i32 {
    boundary(|| {
        valid_buffer(raw.cast_mut(), len, out)?;
        let bytes = input(raw, len)?;
        with_session(id, |s| {
            s.accept(message_id, opcode, status, bytes, now)?;
            let decoded = match s.last_result().ok_or(Failure::Abi(3))? {
                Outcome::Ack => Decoded { kind: 0, value: 0 },
                Outcome::PerEye(n) => Decoded { kind: 1, value: *n },
                Outcome::Blob(_) => Decoded { kind: 2, value: 0 },
                Outcome::DeviceError(n) => Decoded { kind: 3, value: *n },
            };
            out.write(decoded);
            Ok(())
        })
    })
}

/// # Safety
/// `data` and `len` must cover separate writable regions.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_result_blob(
    id: u64,
    data: *mut u8,
    cap: usize,
    len: *mut usize,
) -> i32 {
    boundary(|| {
        valid_buffer(data, cap, len)?;
        with_session(id, |s| {
            let Some(Outcome::Blob(bytes)) = s.last_result() else {
                return Err(Error::NoMatchingReply.into());
            };
            len.write(bytes.len());
            copy(data, cap, bytes)
        })
    })
}

/// # Safety
/// `data` and `out` must cover separate writable regions.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_reply_for(
    id: u64,
    message_id: u32,
    opcode: u32,
    data: *mut u8,
    cap: usize,
    out: *mut ReplyInfo,
) -> i32 {
    boundary(|| {
        valid_buffer(data, cap, out)?;
        with_session(id, |s| match s.reply_for(message_id, opcode)? {
            None => {
                out.write(ReplyInfo {
                    completed: 0,
                    status: 0,
                    length: 0,
                });
                Ok(())
            }
            Some(reply) => {
                out.write(ReplyInfo {
                    completed: 1,
                    status: reply.status,
                    length: reply.payload.len(),
                });
                copy(data, cap, &reply.payload)
            }
        })
    })
}

#[repr(C)]
pub struct ReadFailure {
    length: usize,
    message_id: u32,
    opcode: u32,
}

/// # Safety
/// `data` and `out` must cover separate writable regions.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_failed_read(
    id: u64,
    data: *mut u8,
    cap: usize,
    out: *mut ReadFailure,
) -> i32 {
    boundary(|| {
        valid_buffer(data, cap, out)?;
        with_session(id, |s| match s.failed_read() {
            Some(failure) => {
                let bytes = failure.detail.as_bytes();
                out.write(ReadFailure {
                    length: bytes.len(),
                    message_id: failure.message_id,
                    opcode: failure.opcode,
                });
                copy(data, cap, bytes)
            }
            None => {
                out.write(ReadFailure {
                    length: 0,
                    message_id: 0,
                    opcode: 0,
                });
                Ok(())
            }
        })
    })
}

/// # Safety
/// `out` must point to a writable, aligned uint32.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_expire(id: u64, now: f64, out: *mut u32) -> i32 {
    boundary(|| {
        valid_out(out)?;
        if !now.is_finite() {
            return Err(Error::InvalidTime.into());
        }
        with_session(id, |s| {
            out.write(s.expire(now) as u32);
            Ok(())
        })
    })
}

/// # Safety
/// `raw` must cover `len` readable UTF-8 bytes.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_transport_failed(
    id: u64,
    raw: *const u8,
    len: usize,
) -> i32 {
    boundary(|| {
        let detail = std::str::from_utf8(input(raw, len)?).map_err(|_| Failure::Abi(1))?;
        with_session(id, |s| {
            s.transport_failed(detail);
            Ok(())
        })
    })
}

#[no_mangle]
pub extern "C" fn srl_calibration_disconnect(id: u64) -> i32 {
    boundary(|| {
        with_session(id, |s| {
            s.disconnect();
            Ok(())
        })
    })
}

#[no_mangle]
pub extern "C" fn srl_calibration_reconcile(id: u64, active: u32) -> i32 {
    boundary(|| {
        with_session(id, |s| {
            s.reconcile(flag(active)?)?;
            Ok(())
        })
    })
}

/// # Safety
/// `data` and `len` must cover separate writable regions.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_last_error(
    data: *mut u8,
    cap: usize,
    len: *mut usize,
) -> i32 {
    boundary(|| {
        valid_buffer(data, cap, len)?;
        LAST_ERROR.with(|detail| {
            let detail = detail.borrow();
            len.write(detail.len());
            copy(data, cap, detail.as_bytes())
        })
    })
}

#[no_mangle]
pub extern "C" fn srl_calibration_htc_from_stream_error(stream_error: u32) -> i32 {
    status::htc_error_from_stream_engine(stream_error)
}

#[no_mangle]
pub extern "C" fn srl_calibration_htc_from_stop_restore(wire_status: u32) -> i32 {
    status::htc_error_from_stop_restore_response(wire_status)
}

#[repr(C)]
#[derive(Default)]
pub struct ResponseStatus {
    has_result: u32,
    stream_error: u32,
    htc_error: i32,
}

/// # Safety
/// `out` must point to an aligned writable response status.
#[no_mangle]
pub unsafe extern "C" fn srl_calibration_response_status(
    opcode: u32,
    wire_status: u32,
    out: *mut ResponseStatus,
) -> i32 {
    boundary(|| {
        valid_out(out)?;
        let stream = status::stream_error_from_calibration_response(opcode, wire_status)
            .map_err(|_| Failure::Abi(1))?;
        let mapped = match stream {
            Some(stream_error) => ResponseStatus {
                has_result: 1,
                stream_error,
                htc_error: status::htc_error_from_stream_engine(stream_error),
            },
            None => ResponseStatus::default(),
        };
        out.write(mapped);
        Ok(())
    })
}
