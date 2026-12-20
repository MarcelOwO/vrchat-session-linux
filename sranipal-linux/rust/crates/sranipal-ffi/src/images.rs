//! Owned image assembler handles. No device operations or retained caller pointers.
use sranipal_core::images::{self, Assembler, Image, Pending, Push, PIXELS};
use std::{
    collections::HashMap,
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{Arc, Mutex, OnceLock},
};

const OUTPUT: usize = 32 + 2 * (24 + PIXELS);
#[derive(Default)]
struct Registry {
    last: u64,
    items: HashMap<u64, Arc<Mutex<Assembler>>>,
}
static REGISTRY: OnceLock<Mutex<Registry>> = OnceLock::new();
fn registry() -> &'static Mutex<Registry> {
    REGISTRY.get_or_init(|| Mutex::new(Registry::default()))
}
fn boundary(f: impl FnOnce() -> Result<(), i32>) -> i32 {
    catch_unwind(AssertUnwindSafe(f)).map_or(3, |r| r.err().unwrap_or(0))
}
fn lookup(handle: u64) -> Result<Arc<Mutex<Assembler>>, i32> {
    registry()
        .lock()
        .map_err(|_| 3)?
        .items
        .get(&handle)
        .cloned()
        .ok_or(5)
}
fn record(out: &mut Vec<u8>, pending: &Pending) {
    out.extend(pending.image.eye.to_le_bytes());
    out.extend(pending.image.frame.to_le_bytes());
    out.extend(pending.image.timestamp.to_le_bytes());
    out.extend(pending.arrival.unwrap_or(0.0).to_le_bytes());
    out.extend_from_slice(&pending.image.pixels);
}
fn result(a: &Assembler, disposition: u32, records: [Option<&Pending>; 2]) -> Vec<u8> {
    let pending_mask =
        u32::from(a.pending()[0].is_some()) | (u32::from(a.pending()[1].is_some()) << 1);
    let records_mask = u32::from(records[0].is_some()) | (u32::from(records[1].is_some()) << 1);
    let mut out = Vec::with_capacity(OUTPUT);
    out.extend(a.previous().to_le_bytes());
    out.extend(pending_mask.to_le_bytes());
    out.extend(a.expired().to_le_bytes());
    out.extend(a.maximum().unwrap_or(0.0).to_le_bytes());
    out.extend(disposition.to_le_bytes());
    out.extend(records_mask.to_le_bytes());
    for p in records.into_iter().flatten() {
        record(&mut out, p);
    }
    out
}

/// # Safety
/// handle is one aligned writable u64; no concurrent access to that storage.
#[no_mangle]
pub unsafe extern "C" fn srl_images_create(handle: *mut u64) -> i32 {
    if handle.is_null() || !handle.is_aligned() {
        return 1;
    }
    boundary(|| {
        let mut r = registry().lock().map_err(|_| 3)?;
        let id = r.last.checked_add(1).ok_or(4)?;
        r.items.try_reserve(1).map_err(|_| 4)?;
        r.items
            .insert(id, Arc::new(Mutex::new(Assembler::default())));
        r.last = id;
        handle.write(id);
        Ok(())
    })
}

/// Handles are never reused. An operation already holding the state may finish.
#[no_mangle]
pub extern "C" fn srl_images_close(handle: u64) -> i32 {
    boundary(|| {
        registry()
            .lock()
            .map_err(|_| 3)?
            .items
            .remove(&handle)
            .map(|_| ())
            .ok_or(5)
    })
}

/// Actions: 1 push LE [u32 eye,u32 frame,u64 timestamp,10000 pixels], now seconds;
/// 2 reset; 3 snapshot; 4 configure positive finite maximum age from now.
/// Output format is documented in sranipal_images.h. Capacity >=20080 on every
/// call guarantees no mutation on a capacity failure. Other errors also leave
/// output/written and image state unchanged. A rejected sequence is success.
/// # Safety
/// Pointers cover initialized readable input and writable output storage.
/// written is usize-aligned and disjoint from input/output. Input/output may
/// alias. No concurrent buffer mutation; no caller pointer is retained.
#[no_mangle]
pub unsafe extern "C" fn srl_images_step(
    handle: u64,
    action: u32,
    now: f64,
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    written: *mut usize,
) -> i32 {
    if !(1..=4).contains(&action)
        || (action == 1 && input_len != 16 + PIXELS)
        || (action != 1 && input_len != 0)
        || (input_len > 0 && input.is_null())
        || output.is_null()
        || written.is_null()
        || !written.is_aligned()
        || !(OUTPUT..=isize::MAX as usize).contains(&capacity)
    {
        return 1;
    }
    let Some(end) = (output as usize).checked_add(capacity) else {
        return 1;
    };
    let Some(iend) = (input as usize).checked_add(input_len) else {
        return 1;
    };
    let Some(wend) = (written as usize).checked_add(std::mem::size_of::<usize>()) else {
        return 1;
    };
    if ((output as usize) < wend && (written as usize) < end)
        || (input_len != 0 && (input as usize) < wend && (written as usize) < iend)
    {
        return 1;
    }
    boundary(|| {
        let owner = lookup(handle)?;
        let mut a = owner.lock().map_err(|_| 3)?;
        let mut pair = None;
        let mut disposition = 0;
        match action {
            1 => {
                let data = std::slice::from_raw_parts(input, input_len);
                let image = Image {
                    eye: u32::from_le_bytes(data[..4].try_into().unwrap()),
                    frame: u32::from_le_bytes(data[4..8].try_into().unwrap()),
                    timestamp: u64::from_le_bytes(data[8..16].try_into().unwrap()),
                    pixels: data[16..].to_vec(),
                };
                match a.push(image, Some(now)).map_err(|e| e as i32)? {
                    Push::Dropped => (),
                    Push::Pending => disposition = 1,
                    Push::Paired(p) => {
                        disposition = 2;
                        pair = Some(p);
                    }
                }
            }
            2 => a.reset(),
            3 => (),
            4 => a.configure(now).map_err(|e| e as i32)?,
            _ => unreachable!(),
        }
        let records = if let Some(ref pair) = pair {
            [Some(&pair.0[0]), Some(&pair.0[1])]
        } else if action == 3 {
            [a.pending()[0].as_ref(), a.pending()[1].as_ref()]
        } else {
            [None, None]
        };
        let bytes = result(&a, disposition, records);
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), output, bytes.len());
        written.write(bytes.len());
        Ok(())
    })
}

/// Pure source gate. pending_mask uses bits 0 and 1. Output is [admitted, previous].
/// # Safety
/// output covers two aligned writable u32 values; no concurrent buffer access.
#[no_mangle]
pub unsafe extern "C" fn srl_images_sequence_gate(
    previous: u32,
    pending_mask: u32,
    sequence: u32,
    output: *mut u32,
) -> i32 {
    if pending_mask > 3 || output.is_null() || !output.is_aligned() {
        return 1;
    }
    let (admitted, previous) = images::sequence_gate(
        previous,
        pending_mask & 1 != 0,
        pending_mask & 2 != 0,
        sequence,
    );
    output.write(u32::from(admitted));
    output.add(1).write(previous);
    0
}
