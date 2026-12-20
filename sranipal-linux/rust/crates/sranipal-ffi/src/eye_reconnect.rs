//! Eye recovery ownership. No transport or device I/O.
use sranipal_core::eye_reconnect::{
    Error, Identity, Start, Supervisor, MAX_HID_SERIAL, MAX_PORT, MAX_UNIT,
};
use std::{
    collections::HashMap,
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{Mutex, OnceLock},
};

const MAX_IDENTITY: usize = 8 + 2 * MAX_PORT + MAX_UNIT + MAX_HID_SERIAL;
const ABSENT: u16 = u16::MAX;

#[derive(Default)]
struct Registry {
    last: u64,
    supervisors: HashMap<u64, Supervisor>,
}

fn registry() -> &'static Mutex<Registry> {
    static REGISTRY: OnceLock<Mutex<Registry>> = OnceLock::new();
    REGISTRY.get_or_init(Default::default)
}

fn flag(value: u32) -> Result<bool, i32> {
    match value {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(1),
    }
}

fn status(error: Error) -> i32 {
    match error {
        Error::InvalidPolicy | Error::InvalidIdentity => 1,
        Error::AlreadyBound | Error::ExplicitIdentity => 2,
        Error::CounterExhausted => 4,
    }
}

fn boundary(op: impl FnOnce() -> Result<(), i32>) -> i32 {
    catch_unwind(AssertUnwindSafe(op)).map_or(3, |r| r.err().unwrap_or(0))
}

fn decode(raw: &[u8]) -> Option<Identity> {
    let (header, mut body) = raw.split_at_checked(8)?;
    let mut fields = [None; 4];
    for (slot, [lo, hi]) in fields.iter_mut().zip(header.as_chunks::<2>().0) {
        let count = u16::from_le_bytes([*lo, *hi]);
        if count != ABSENT {
            let (data, tail) = body.split_at_checked(usize::from(count))?;
            *slot = Some(data);
            body = tail;
        }
    }
    if !body.is_empty() {
        return None;
    }
    let [usb, unit, hid, serial] = fields;
    let text = |b: &[u8]| std::str::from_utf8(b).map(str::to_owned);
    Some(Identity {
        usb_port: text(usb?).ok()?,
        unit_serial: text(unit?).ok()?,
        hid_port: hid.map(text).transpose().ok()?,
        hid_serial: serial.map(<[u8]>::to_vec),
    })
}

fn encode(state: &Supervisor) -> Vec<u8> {
    let mut raw = state.attempts().to_le_bytes().to_vec();
    if let Some(id) = state.identity() {
        let fields = [
            Some(id.usb_port.as_bytes()),
            Some(id.unit_serial.as_bytes()),
            id.hid_port.as_deref().map(str::as_bytes),
            id.hid_serial.as_deref(),
        ];
        for field in fields {
            raw.extend(field.map_or(ABSENT, |b| b.len() as u16).to_le_bytes());
        }
        for data in fields.into_iter().flatten() {
            raw.extend_from_slice(data);
        }
    }
    raw
}

/// # Safety
/// Output must be an aligned writable handle for the duration of the call.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_reconnect_create(
    learn: u32,
    limit: u64,
    interval: f64,
    out: *mut u64,
) -> i32 {
    boundary(|| {
        if out.is_null() || !out.is_aligned() {
            return Err(1);
        }
        let s = Supervisor::new(flag(learn)?, limit, interval).map_err(status)?;
        let mut registry = registry().lock().map_err(|_| 3)?;
        let id = registry.last.checked_add(1).ok_or(4)?;
        registry.supervisors.try_reserve(1).map_err(|_| 4)?;
        registry.last = id;
        registry.supervisors.insert(id, s);
        out.write(id);
        Ok(())
    })
}

#[no_mangle]
pub extern "C" fn srl_eye_reconnect_close(id: u64) -> i32 {
    boundary(|| {
        registry().lock().map_err(|_| 3)?.supervisors.remove(&id);
        Ok(())
    })
}

/// # Safety
/// Input must remain readable at its declared length for this call.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_reconnect_bind(id: u64, input: *const u8, length: usize) -> i32 {
    boundary(|| {
        if input.is_null() || !(8..=MAX_IDENTITY).contains(&length) {
            return Err(1);
        }
        let identity = decode(std::slice::from_raw_parts(input, length)).ok_or(1)?;
        registry()
            .lock()
            .map_err(|_| 3)?
            .supervisors
            .get_mut(&id)
            .ok_or(5)?
            .bind_streaming(identity)
            .map_err(status)
    })
}

/// # Safety
/// Output must be writable at its declared length. No other thread may access that buffer.
/// Returns the byte count, or a negative error. Failed calls preserve output.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_reconnect_state(id: u64, out: *mut u8, capacity: usize) -> i32 {
    let r = catch_unwind(AssertUnwindSafe(|| -> Result<i32, i32> {
        if out.is_null() || capacity < 8 {
            return Err(1);
        }
        let r = registry().lock().map_err(|_| 3)?;
        let bytes = encode(r.supervisors.get(&id).ok_or(5)?);
        if capacity < bytes.len() {
            return Err(1);
        }
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), out, bytes.len());
        Ok(bytes.len() as i32)
    }));
    r.unwrap_or(Err(3)).unwrap_or_else(|e| -e)
}

/// # Safety
/// Delay must be an aligned writable double. Zero means propagate the original error.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_reconnect_retry(
    id: u64,
    has_remaining: u32,
    remaining: f64,
    delay: *mut f64,
) -> i32 {
    boundary(|| {
        if delay.is_null() || !delay.is_aligned() {
            return Err(1);
        }
        let remaining = flag(has_remaining)?.then_some(remaining);
        let delay_value = registry()
            .lock()
            .map_err(|_| 3)?
            .supervisors
            .get_mut(&id)
            .ok_or(5)?
            .retry(remaining)
            .map_err(status)?;
        delay.write(delay_value.unwrap_or(0.));
        Ok(())
    })
}

/// Pure startup decision; positive result codes are listed in the public header.
#[no_mangle]
pub extern "C" fn srl_eye_reconnect_start(
    stopped: u32,
    require_fresh: u32,
    has_remaining: u32,
    remaining: f64,
) -> i32 {
    let (Ok(stopped), Ok(fresh), Ok(has_remaining)) =
        (flag(stopped), flag(require_fresh), flag(has_remaining))
    else {
        return -1;
    };
    match Supervisor::start(stopped, fresh, has_remaining.then_some(remaining)) {
        Ok(Start::Run) => 0,
        Ok(Start::Stop(0)) => 1,
        Ok(Start::Stop(_)) => 2,
        Ok(Start::Expired) => 3,
        Err(_) => -1,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn malformed_records_and_small_outputs_preserve_bound_identity() {
        let mut h = 0;
        unsafe { assert_eq!(srl_eye_reconnect_create(1, 0, 1., &mut h), 0) };
        let mut data = [0xa5; 64];
        let bound = [
            3, 0, 4, 0, 255, 255, 2, 0, b'1', b'-', b'2', b' ', b'U', b'n', b' ', 0, 255,
        ];
        unsafe {
            for invalid in [&bound[..7], &bound[..bound.len() - 1], &[255; 9][..]] {
                assert_eq!(
                    srl_eye_reconnect_bind(h, invalid.as_ptr(), invalid.len()),
                    1
                );
                assert_eq!(srl_eye_reconnect_state(h, data.as_mut_ptr(), data.len()), 8);
                assert_eq!(&data[..8], &[0; 8]);
            }
            assert_eq!(srl_eye_reconnect_bind(h, bound.as_ptr(), bound.len()), 0);
            assert_eq!(srl_eye_reconnect_bind(h, bound.as_ptr(), bound.len()), 2);
            data.fill(0xa5);
            assert_eq!(srl_eye_reconnect_state(h, data.as_mut_ptr(), 24), -1);
            assert_eq!(data, [0xa5; 64]);
            assert_eq!(
                srl_eye_reconnect_state(h, data.as_mut_ptr(), data.len()),
                25
            );
            assert_eq!(&data[8..25], &bound);
        }
        assert_eq!(srl_eye_reconnect_close(h), 0);
    }

    #[test]
    fn invalid_retry_and_closed_handles_do_not_commit_output() {
        let mut h = 123;
        let mut delay = -7.;
        unsafe {
            assert_eq!(srl_eye_reconnect_create(2, 3, 1., &mut h), 1);
            assert_eq!(h, 123);
            assert_eq!(srl_eye_reconnect_create(0, 1, 0.5, &mut h), 0);
            assert_eq!(srl_eye_reconnect_retry(h, 2, 0.1, &mut delay), 1);
            assert_eq!(delay, -7.);
            assert_eq!(srl_eye_reconnect_retry(h, 1, 0.1, &mut delay), 0);
            assert_eq!(delay, 0.1);
            assert_eq!(srl_eye_reconnect_start(1, 0, 0, 0.), 1);
            assert_eq!(srl_eye_reconnect_start(1, 1, 1, -1.), 2);
            assert_eq!(srl_eye_reconnect_start(0, 0, 1, 0.), 3);
            assert_eq!(srl_eye_reconnect_start(0, 0, 2, 0.), -1);
            assert_eq!(srl_eye_reconnect_close(h), 0);
            assert_eq!(srl_eye_reconnect_close(h), 0);
            assert_eq!(srl_eye_reconnect_retry(h, 1, 0.1, &mut delay), 5);
            assert_eq!(delay, 0.1);
        }
    }
}
