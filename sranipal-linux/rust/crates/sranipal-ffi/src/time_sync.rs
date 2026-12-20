use sranipal_core::time_sync::{self, Entry, Estimator, Sample};
use std::{
    collections::HashMap,
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{Arc, Mutex, OnceLock},
};
const OUTPUT: usize = 416;
#[derive(Default)]
struct Registry {
    last: u64,
    states: HashMap<u64, Arc<Mutex<Estimator>>>,
}
static REGISTRY: OnceLock<Mutex<Registry>> = OnceLock::new();
fn registry() -> &'static Mutex<Registry> {
    REGISTRY.get_or_init(|| Mutex::new(Registry::default()))
}
fn owner(handle: u64) -> Result<Arc<Mutex<Estimator>>, i32> {
    registry()
        .lock()
        .map_err(|_| 3)?
        .states
        .get(&handle)
        .cloned()
        .ok_or(5)
}
fn boundary(f: impl FnOnce() -> Result<(), i32>) -> i32 {
    catch_unwind(AssertUnwindSafe(f)).map_or(3, |r| r.err().unwrap_or(0))
}
fn valid(
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    written: *mut usize,
    minimum: usize,
) -> bool {
    if (input_len > 0 && input.is_null())
        || output.is_null()
        || written.is_null()
        || !written.is_aligned()
        || !(minimum..=isize::MAX as usize).contains(&capacity)
    {
        return false;
    }
    let Some(end) = (output as usize).checked_add(capacity) else {
        return false;
    };
    let Some(iend) = (input as usize).checked_add(input_len) else {
        return false;
    };
    let Some(wend) = (written as usize).checked_add(std::mem::size_of::<usize>()) else {
        return false;
    };
    !((output as usize) < wend && (written as usize) < end)
        && !(input_len > 0 && (input as usize) < wend && (written as usize) < iend)
}
fn entry(out: &mut Vec<u8>, e: Option<Entry>) {
    let e = e.unwrap_or_default();
    for n in [e.identity, e.sample.before, e.sample.after, e.sample.device] {
        out.extend(n.to_le_bytes());
    }
}
fn snapshot(e: &Estimator, accepted: bool) -> Vec<u8> {
    let mut out = Vec::with_capacity(OUTPUT);
    let flags = u32::from(e.offset().is_some())
        | u32::from(e.last().is_some()) << 1
        | u32::from(e.selected().is_some()) << 2;
    out.extend(e.revision().to_le_bytes());
    out.extend(e.offset().unwrap_or(0).to_le_bytes());
    out.extend(flags.to_le_bytes());
    out.extend((e.samples().len() as u32).to_le_bytes());
    out.extend(u32::from(accepted).to_le_bytes());
    out.extend(0u32.to_le_bytes());
    entry(&mut out, e.last());
    entry(&mut out, e.selected());
    for sample in e.samples() {
        entry(&mut out, Some(*sample));
    }
    out
}
/// # Safety
/// handle is an aligned writable u64, without concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_timesync_create(handle: *mut u64) -> i32 {
    if handle.is_null() || !handle.is_aligned() {
        return 1;
    }
    boundary(|| {
        let mut r = registry().lock().map_err(|_| 3)?;
        let id = r.last.checked_add(1).ok_or(4)?;
        r.states.try_reserve(1).map_err(|_| 4)?;
        r.states
            .insert(id, Arc::new(Mutex::new(Estimator::default())));
        r.last = id;
        handle.write(id);
        Ok(())
    })
}
#[no_mangle]
pub extern "C" fn srl_timesync_close(handle: u64) -> i32 {
    boundary(|| {
        registry()
            .lock()
            .map_err(|_| 3)?
            .states
            .remove(&handle)
            .map(|_| ())
            .ok_or(5)
    })
}
/// Actions 1 update (three LE u64 timestamps), 2 reset, 3 snapshot,
/// 4 replay-only offset injection (u8 presence, LE i64 offset). No I/O.
/// Output is documented in sranipal_time_sync.h. Errors preserve state/output.
/// # Safety
/// Pointers cover valid input/output ranges; written is aligned and disjoint
/// from both. Input/output may alias. No concurrent buffer writes or retained pointers.
#[no_mangle]
pub unsafe extern "C" fn srl_timesync_step(
    handle: u64,
    action: u32,
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    written: *mut usize,
) -> i32 {
    let needed = match action {
        1 => 24,
        2 | 3 => 0,
        4 => 9,
        _ => return 1,
    };
    if input_len != needed || !valid(input, input_len, output, capacity, written, OUTPUT) {
        return 1;
    }
    boundary(|| {
        let owner = owner(handle)?;
        let mut state = owner.lock().map_err(|_| 3)?;
        let data = if input_len == 0 {
            &[][..]
        } else {
            std::slice::from_raw_parts(input, input_len)
        };
        let mut accepted = false;
        match action {
            1 => {
                let number = |i| u64::from_le_bytes(data[i..i + 8].try_into().unwrap());
                accepted = state
                    .update(Sample {
                        before: number(0),
                        after: number(8),
                        device: number(16),
                    })
                    .map_err(|e| e as i32)?;
            }
            2 => state.reset(),
            3 => (),
            4 => {
                if data[0] > 1 {
                    return Err(1);
                }
                let value = i64::from_le_bytes(data[1..9].try_into().unwrap());
                state.set_offset(if data[0] != 0 { Some(value) } else { None });
            }
            _ => unreachable!(),
        }
        let bytes = snapshot(&state, accepted);
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), output, bytes.len());
        written.write(bytes.len());
        Ok(())
    })
}
/// Query the selected offset and its sample together without copying the
/// estimator's sample ring. Both values are read under the same owner lock.
#[no_mangle]
pub extern "C" fn srl_timesync_wearable_gate(
    handle: u64,
    now_us: u64,
    has_max_age: u32,
    max_age: f64,
) -> i32 {
    let maximum = match has_max_age {
        0 => None,
        1 => Some(max_age),
        _ => return -1,
    };
    let result = catch_unwind(AssertUnwindSafe(|| -> Result<i32, i32> {
        let owner = owner(handle)?;
        let estimator = owner.lock().map_err(|_| 3)?;
        let gate = sranipal_core::eye_clock::gate(
            estimator.offset().is_some(),
            estimator.selected().map(|e| e.sample.after),
            now_us,
            maximum,
        )
        .map_err(|_| 1)?;
        Ok(gate as i32)
    }));
    result.map_or(-3, |decision| decision.unwrap_or_else(|error| -error))
}

/// Codecs 1 legacy query, 2 legacy reply, 3 ctrl1 reply, 4 ctrl1 setup,
/// 5 legacy OUT setup, 6 legacy IN setup. Capacity >=22; no I/O or state.
/// # Safety
/// Same pointer rules as srl_timesync_step; input/output aliasing supported.
#[no_mangle]
pub unsafe extern "C" fn srl_tracker_clock_codec(
    kind: u32,
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    written: *mut usize,
) -> i32 {
    let needed = match kind {
        1 | 4..=6 => 0,
        2 => 22,
        3 => 8,
        _ => return 1,
    };
    if input_len != needed || !valid(input, input_len, output, capacity, written, 22) {
        return 1;
    }
    boundary(|| {
        let data = if input_len == 0 {
            &[][..]
        } else {
            std::slice::from_raw_parts(input, input_len)
        };
        let out = match kind {
            1 => time_sync::legacy_request().to_vec(),
            2 => time_sync::decode_legacy(data)
                .map_err(|e| e as i32)?
                .to_le_bytes()
                .to_vec(),
            3 => time_sync::decode_ctrl1(data)
                .map_err(|e| e as i32)?
                .to_le_bytes()
                .to_vec(),
            _ => time_sync::setup(kind - 3).map_err(|e| e as i32)?.to_vec(),
        };
        std::ptr::copy_nonoverlapping(out.as_ptr(), output, out.len());
        written.write(out.len());
        Ok(())
    })
}
