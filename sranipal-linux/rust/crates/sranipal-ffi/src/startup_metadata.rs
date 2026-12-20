//! C access to the read-only platform startup metadata sequence.
use sranipal_core::{
    control::MAX_PAYLOAD,
    startup_metadata::{MetadataError, StartupMetadata},
};
use std::{
    collections::HashMap,
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{Mutex, OnceLock},
};

const INVALID: i32 = 1;
const TOO_SMALL: i32 = 2;
const INTERNAL: i32 = 3;
const CLOSED: i32 = 4;
const SESSION_ERROR: i32 = 10;
const PROTOCOL_ERROR: i32 = 11;
const OLD_VERSION: i32 = 12;
const WRONG_REQUEST: i32 = 13;

#[derive(Default)]
struct Sessions {
    last: u64,
    active: HashMap<u64, StartupMetadata>,
}

fn sessions() -> &'static Mutex<Sessions> {
    static SESSIONS: OnceLock<Mutex<Sessions>> = OnceLock::new();
    SESSIONS.get_or_init(Default::default)
}

#[repr(C)]
pub struct Reply {
    written: usize,
    next_opcode: u32,
}

fn boundary(f: impl FnOnce() -> Result<i32, i32>) -> i32 {
    catch_unwind(AssertUnwindSafe(f))
        .unwrap_or(Err(INTERNAL))
        .unwrap_or_else(|code| code)
}

/// # Safety
/// If present, serial points to length readable bytes. The optional serial
/// pointer may be null only with zero length. Out is an aligned writable u64.
#[no_mangle]
pub unsafe extern "C" fn srl_startup_metadata_create(
    version: u32,
    serial: *const u8,
    length: usize,
    discover: u32,
    out: *mut u64,
) -> i32 {
    boundary(|| {
        if out.is_null()
            || !out.is_aligned()
            || discover > 1
            || length > 4096
            || (serial as usize).checked_add(length).is_none()
        {
            return Err(INVALID);
        }
        let expected = if serial.is_null() {
            if length != 0 {
                return Err(INVALID);
            }
            None
        } else {
            Some(
                std::str::from_utf8(std::slice::from_raw_parts(serial, length))
                    .map_err(|_| INVALID)?,
            )
        };
        let metadata =
            StartupMetadata::new(version, expected, discover == 1).map_err(|_| INVALID)?;
        let mut sessions = sessions().lock().map_err(|_| INTERNAL)?;
        let id = sessions.last.checked_add(1).ok_or(INTERNAL)?;
        sessions.active.try_reserve(1).map_err(|_| INTERNAL)?;
        sessions.active.insert(id, metadata);
        sessions.last = id;
        out.write(id);
        Ok(0)
    })
}

#[no_mangle]
pub extern "C" fn srl_startup_metadata_close(id: u64) -> i32 {
    boundary(|| {
        sessions().lock().map_err(|_| INTERNAL)?.active.remove(&id);
        Ok(0)
    })
}

fn error_output(error: MetadataError) -> Result<(i32, Vec<u8>), i32> {
    let code = match &error {
        MetadataError::EmptySerial | MetadataError::SerialMismatch => SESSION_ERROR,
        MetadataError::InvalidExpectedSerial => return Err(INVALID),
        MetadataError::UnsupportedVersion { unit, .. } => {
            return Ok((OLD_VERSION, serde_json::to_vec(unit).map_err(|_| INTERNAL)?));
        }
        MetadataError::UnexpectedOpcode { .. } => WRONG_REQUEST,
        MetadataError::Codec(_)
        | MetadataError::MissingIntegrationType
        | MetadataError::InvalidPropertyBoolean(_) => PROTOCOL_ERROR,
    };
    Ok((code, error.to_string().into_bytes()))
}

/// Accept one correlated, successful service reply. Output and the session
/// transition are committed together. A sizing retry consumes no reply.
///
/// # Safety
/// All nonempty buffers must be valid at their declared lengths. Reply is
/// aligned, writable and disjoint from output. Input and output may overlap.
/// The caller must exclude concurrent mutation of its buffers.
#[no_mangle]
pub unsafe extern "C" fn srl_startup_metadata_accept(
    id: u64,
    opcode: u32,
    input: *const u8,
    length: usize,
    output: *mut u8,
    capacity: usize,
    reply: *mut Reply,
) -> i32 {
    boundary(|| {
        if reply.is_null()
            || !reply.is_aligned()
            || length > MAX_PAYLOAD
            || (input.is_null() && length != 0)
            || (output.is_null() && capacity != 0)
            || capacity > isize::MAX as usize
            || (input as usize).checked_add(length).is_none()
        {
            return Err(INVALID);
        }
        let reply_end = (reply as usize)
            .checked_add(size_of::<Reply>())
            .ok_or(INVALID)?;
        let out_end = (output as usize).checked_add(capacity).ok_or(INVALID)?;
        if capacity != 0 && (reply as usize) < out_end && (output as usize) < reply_end {
            return Err(INVALID);
        }
        let mut sessions = sessions().lock().map_err(|_| INTERNAL)?;
        let session = sessions.active.get_mut(&id).ok_or(CLOSED)?;
        let mut next = session.clone();
        let data = if length == 0 {
            &[]
        } else {
            std::slice::from_raw_parts(input, length)
        };
        let (code, bytes) = match next.accept(opcode, data) {
            Ok(value) => (0, serde_json::to_vec(&value).map_err(|_| INTERNAL)?),
            Err(error) => error_output(error)?,
        };
        if bytes.len() > capacity {
            reply.write(Reply {
                written: bytes.len(),
                next_opcode: session.next_opcode().unwrap_or(0),
            });
            return Ok(TOO_SMALL);
        }
        if !bytes.is_empty() {
            std::ptr::copy_nonoverlapping(bytes.as_ptr(), output, bytes.len());
        }
        reply.write(Reply {
            written: bytes.len(),
            next_opcode: next.next_opcode().unwrap_or(0),
        });
        *session = next;
        Ok(code)
    })
}
