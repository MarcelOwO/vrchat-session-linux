use super::wire::{lookup, State};
use sranipal_core::usb::{self, Error, Profile};
use std::panic::{catch_unwind, AssertUnwindSafe};

fn transform(action: u32, option: u32, data: &[u8]) -> Result<Vec<u8>, Error> {
    match action {
        1 => {
            let profile = match option {
                1 => Profile::Revision,
                2 => Profile::Platform,
                _ => return Err(Error::Format),
            };
            let fields = usb::device_info(data, profile)?;
            let mut out = (fields.len() as u32).to_le_bytes().to_vec();
            for (key, value) in fields {
                for text in [key, value] {
                    out.extend((text.len() as u32).to_le_bytes());
                    out.extend(text.as_bytes());
                }
            }
            Ok(out)
        }
        2 if data.is_empty() => Ok(usb::info_request().to_vec()),
        3 => {
            let channel = match (option, data.len()) {
                (1 | 2, 0) => 0,
                (3 | 4, 4) => u32::from_le_bytes(data.try_into().unwrap()),
                _ => return Err(Error::Format),
            };
            Ok(usb::setup(option, channel)?.to_vec())
        }
        4 => {
            usb::descriptor(data)?;
            Ok(Vec::new())
        }
        5 => Ok(usb::topology(data)?.into_bytes()),
        _ => Err(Error::Format),
    }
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
/// Metadata/identity/control codecs only; no kernel or device operations.
/// # Safety
/// Valid caller-owned input/output buffers, separate aligned written pointer,
/// and no concurrent mutation. Input/output may alias; no pointers retained.
#[no_mangle]
pub unsafe extern "C" fn srl_usb_transform(
    action: u32,
    option: u32,
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    written: *mut usize,
) -> i32 {
    if input_len > 512 || !valid(input, input_len, output, capacity, written, 0) {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let data = if input_len == 0 {
            &[][..]
        } else {
            std::slice::from_raw_parts(input, input_len)
        };
        let out = match transform(action, option, data) {
            Ok(v) => v,
            Err(e) => return e as i32,
        };
        if out.len() > capacity {
            return 1;
        }
        std::ptr::copy_nonoverlapping(out.as_ptr(), output, out.len());
        written.write(out.len());
        0
    }))
    .unwrap_or(3)
}
/// State created with srl_wire_create(6,0), retired with srl_wire_close.
/// Output is five LE u32: query, probe, open mask, busy mask, result.
/// Actions 0 snapshot, 1 query check, 2 query begin, 3 query complete,
/// 4 probe begin, 5 probe complete (option 2 legacy/3 ctrl1), 6 channel check,
/// 7 channel begin, 8 channel complete (option 0 close/1 open), 9 next unused.
/// Errors leave state/output/written unchanged. Begin marks requests uncertain.
/// # Safety
/// Output covers capacity bytes, written is separately aligned and disjoint.
/// No concurrent buffer mutation or retained pointers. No I/O.
#[no_mangle]
pub unsafe extern "C" fn srl_usb_startup(
    handle: u64,
    action: u32,
    channel: u32,
    option: u32,
    output: *mut u8,
    capacity: usize,
    written: *mut usize,
) -> i32 {
    if !valid(std::ptr::null(), 0, output, capacity, written, 20) {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let owner = match lookup(handle) {
            Ok(v) => v,
            Err(e) => return e,
        };
        let mut state = match owner.lock() {
            Ok(v) => v,
            Err(_) => return 3,
        };
        let State::UsbStartup(s) = &mut *state else {
            return 5;
        };
        if (6..=8).contains(&action) && option > 1 {
            return Error::Format as i32;
        }
        let mut result = 0;
        let operation = match action {
            0 => Ok(()),
            1 => s.query_check(),
            2 => s.query_begin(),
            3 => s.query_complete(),
            4 => s.probe_begin(),
            5 => s.probe_complete(option),
            6 => s.channel_check(channel, option == 1),
            7 => s.channel_begin(channel, option == 1),
            8 => s.channel_complete(channel, option == 1),
            9 => s.next_unused().map(|v| result = v),
            _ => Err(Error::Format),
        };
        if let Err(e) = operation {
            return e as i32;
        }
        let mut bytes = Vec::with_capacity(20);
        for v in s.snapshot() {
            bytes.extend(v.to_le_bytes());
        }
        bytes.extend(result.to_le_bytes());
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), output, bytes.len());
        written.write(bytes.len());
        0
    }))
    .unwrap_or(3)
}
