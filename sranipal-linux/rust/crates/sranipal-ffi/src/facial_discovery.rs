use super::usb_io::{data, valid, Response};
use super::v4l2::candidate;
use sranipal_v4l2::{
    discovery::{self, Camera, Choice},
    sys::System,
    Candidate, Device, Error,
};
use std::{
    fmt::Write,
    panic::{catch_unwind, AssertUnwindSafe},
    path::Path,
};
const LIMIT: usize = 32 * 1024 * 1024;
fn encode(c: &Candidate) -> Option<Vec<u8>> {
    let mut serial = String::new();
    if let Some(bytes) = &c.serial {
        for b in bytes {
            write!(&mut serial, "{b:02x}").ok()?;
        }
    } else {
        serial.push('-');
    }
    Some(
        [
            c.node.clone(),
            c.interface.to_str()?.to_owned(),
            c.usb_id.clone().unwrap_or_default(),
            c.name.clone(),
            c.index.map_or("-".into(), |v| v.to_string()),
            serial,
            c.sysfs.to_str()?.to_owned(),
        ]
        .join("\0")
        .into_bytes(),
    )
}
fn packet(raw: &[u8]) -> Option<Vec<Camera>> {
    if raw.len() < 4 {
        return None;
    }
    let count = u32::from_le_bytes(raw[..4].try_into().ok()?) as usize;
    if count > discovery::MAX_CAMERAS {
        return None;
    }
    let mut at = 4;
    let mut cameras = Vec::new();
    for _ in 0..count {
        if raw.len() - at < 8 {
            return None;
        }
        let priority = u32::from_le_bytes(raw[at..at + 4].try_into().ok()?);
        let length = u32::from_le_bytes(raw[at + 4..at + 8].try_into().ok()?) as usize;
        at += 8;
        if length > 20000 || length > raw.len() - at {
            return None;
        }
        cameras.push(Camera {
            priority,
            candidate: candidate(&raw[at..at + length])?,
        });
        at += length;
    }
    if at != raw.len() {
        return None;
    }
    Some(cameras)
}
unsafe fn failure(e: Error, response: *mut Response) -> i32 {
    response.write(Response {
        errno: e.errno,
        ..Default::default()
    });
    e.kind as i32
}
#[no_mangle]
pub extern "C" fn srl_facial_discovery_abi_version() -> u32 {
    1
}
#[no_mangle]
pub extern "C" fn srl_facial_probe_ioctl() -> u64 {
    sranipal_v4l2::sys::TRY_FMT
}
/// Sysfs-only inventory. Output count u32, then priority u32,record length u32,
/// seven-field capture records. Status6 means short output; Response.written is
/// required size. Each call is a fresh inventory, never retained across calls.
/// # Safety
/// Input UTF8 root<=4096, output<=32MiB; aligned/disjoint Response. No concurrent
/// mutation. Input/output can alias. No retained pointers or device opens.
#[no_mangle]
pub unsafe extern "C" fn srl_facial_discover(
    input: *const u8,
    length: usize,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    if length > 4096 || capacity > LIMIT || !valid(input, length, output, capacity, response) {
        return 1;
    }
    let Ok(root) = std::str::from_utf8(data(input, length)) else {
        return 1;
    };
    catch_unwind(AssertUnwindSafe(|| {
        let cameras = match discovery::discover(&mut System, Path::new(root)) {
            Ok(v) => v,
            Err(e) => return failure(e, response),
        };
        let mut raw = Vec::new();
        raw.extend((cameras.len() as u32).to_le_bytes());
        for c in cameras {
            let Some(record) = encode(&c.candidate) else {
                return 1;
            };
            raw.extend(c.priority.to_le_bytes());
            raw.extend((record.len() as u32).to_le_bytes());
            raw.extend(record);
        }
        if raw.len() > LIMIT {
            return 1;
        }
        if raw.len() > capacity {
            response.write(Response {
                written: raw.len(),
                ..Default::default()
            });
            return 6;
        }
        std::ptr::copy_nonoverlapping(raw.as_ptr(), output, raw.len());
        response.write(Response {
            written: raw.len(),
            ..Default::default()
        });
        0
    }))
    .unwrap_or(3)
}
/// Pure camera ID(action0,64 ASCII bytes) or preference(action1,flags has/value
/// rank). Same seven-field capture record; neither action opens a device.
/// # Safety
/// Input<=20000, output covers capacity; Response aligned/disjoint. Input/output
/// may alias; no concurrent mutation. ABI failures leave outputs unchanged.
#[no_mangle]
pub unsafe extern "C" fn srl_facial_metadata(
    action: u32,
    input: *const u8,
    length: usize,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    if action > 1
        || length > 20000
        || (action == 0 && capacity < 64)
        || !valid(input, length, output, capacity, response)
    {
        return 1;
    }
    let Some(c) = candidate(data(input, length)) else {
        return 1;
    };
    catch_unwind(AssertUnwindSafe(|| {
        // This also validates the record for the classification-only operation.
        let id = match discovery::camera_id(&c) {
            Ok(id) => id,
            Err(e) => return failure(e, response),
        };
        let mut answer = Response::default();
        if action == 0 {
            std::ptr::copy_nonoverlapping(id.as_ptr(), output, 64);
            answer.written = 64;
        } else if let Some(rank) = discovery::priority(c.usb_id.as_deref(), &c.name) {
            answer.flags = 1;
            answer.value = rank as u64;
        }
        response.write(answer);
        0
    }))
    .unwrap_or(3)
}
/// Read-only open, identity recheck, QUERYCAP, TRY_FMT, close once. flags1 means
/// known result in value0/1; flags0 means TRY_FMT unavailable. No sensor I/O.
/// # Safety
/// Input capture record<=20000; aligned/disjoint Response, no concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_facial_probe(
    input: *const u8,
    length: usize,
    response: *mut Response,
) -> i32 {
    if length > 20000 || !valid(input, length, std::ptr::null_mut(), 0, response) {
        return 1;
    }
    let Some(c) = candidate(data(input, length)) else {
        return 1;
    };
    catch_unwind(AssertUnwindSafe(|| match Device::probe(System, &c) {
        Ok(v) => {
            response.write(Response {
                flags: u32::from(v.is_some()),
                value: u64::from(v.unwrap_or(false)),
                ..Default::default()
            });
            0
        }
        Err(e) => failure(e, response),
    }))
    .unwrap_or(3)
}
/// Mode0 preferred,1 explicit node(selector UTF8),2 auto(flags1 confirmed-only),
/// 3 reconnect(selector original capture record). Input camera packet<=32MiB.
/// Modes0/1 and unique reconnect never probe. Auto invokes read-only native
/// probes; errors/identity loss cannot become successful selections.
/// # Safety
/// Buffers cover lengths; aligned Response disjoint from both. No concurrent
/// mutation; no retained pointers. Response.value indexes original input list.
#[no_mangle]
pub unsafe extern "C" fn srl_facial_select(
    input: *const u8,
    length: usize,
    mode: u32,
    flags: u32,
    selector: *const u8,
    selector_length: usize,
    response: *mut Response,
) -> i32 {
    if length > LIMIT
        || selector_length > 20000
        || mode > 3
        || flags > 1
        || (flags != 0 && mode != 2)
        || !valid(input, length, std::ptr::null_mut(), 0, response)
        || !valid(selector, selector_length, std::ptr::null_mut(), 0, response)
    {
        return 1;
    }
    let Some(cameras) = packet(data(input, length)) else {
        return 1;
    };
    let selector = data(selector, selector_length);
    let original = if mode == 3 {
        match candidate(selector) {
            Some(c) => Some(c),
            None => return 1,
        }
    } else {
        None
    };
    let choice = match mode {
        0 if selector.is_empty() => Choice::Preferred,
        1 => match std::str::from_utf8(selector) {
            Ok(node) if node.len() <= 4096 && !node.contains('\0') => Choice::Node(node),
            _ => return 1,
        },
        2 if selector.is_empty() => Choice::Auto {
            confirmed: flags != 0,
        },
        3 => Choice::Reconnect(original.as_ref().unwrap()),
        _ => return 1,
    };
    catch_unwind(AssertUnwindSafe(|| {
        match discovery::select(&cameras, choice, |c| Device::probe(System, c)) {
            Ok(index) => {
                response.write(Response {
                    value: index as u64,
                    ..Default::default()
                });
                0
            }
            Err(e) => failure(e, response),
        }
    }))
    .unwrap_or(3)
}
