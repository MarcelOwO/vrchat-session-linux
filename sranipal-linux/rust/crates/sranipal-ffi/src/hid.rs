use super::usb_io::{data, valid, Response};
use sranipal_core::hid;
use sranipal_hid::{sys::System, Device, Error};
use std::{
    collections::HashMap,
    panic::{catch_unwind, AssertUnwindSafe},
    path::Path,
    sync::{Arc, Mutex, OnceLock},
};
type Owner = Arc<Mutex<Option<Device<System>>>>;
#[derive(Default)]
struct Registry {
    last: u64,
    owners: HashMap<u64, Owner>,
}
static REGISTRY: OnceLock<Mutex<Registry>> = OnceLock::new();
fn registry() -> &'static Mutex<Registry> {
    REGISTRY.get_or_init(|| Mutex::new(Registry::default()))
}
pub(super) fn worker_transport(
    handle: u64,
    own: bool,
) -> Result<sranipal_hid::worker::DeviceTransport<System>, i32> {
    let owner = registry()
        .lock()
        .map_err(|_| 3)?
        .owners
        .get(&handle)
        .cloned()
        .ok_or(5)?;
    let transport =
        sranipal_hid::worker::DeviceTransport::from_shared(owner, own).map_err(|e| {
            if e.kind == sranipal_hid::Kind::State {
                5
            } else {
                3
            }
        })?;
    if own {
        registry()
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .owners
            .remove(&handle);
    }
    Ok(transport)
}
unsafe fn finish(result: Result<Response, Error>, response: *mut Response) -> i32 {
    match result {
        Ok(v) => {
            response.write(v);
            0
        }
        Err(e) => {
            response.write(Response {
                errno: e.errno,
                ..Default::default()
            });
            e.kind as i32
        }
    }
}
#[no_mangle]
pub extern "C" fn srl_hid_abi_version() -> u32 {
    1
}
/// Pure codecs: 1 parse status, 2 CRC (nonce then serial), 3 keepalive (report
/// then serial), 4 initial request, 5 predictor status (option uint8), 6 usages,
/// 7 descriptor tracking feature, 8 valid feature, 9 Linux ioctl values.
/// # Safety
/// Valid caller-owned input/output regions, separate aligned Response. Input
/// and output may alias. No concurrent mutation or pointers retained. Errors
/// leave both outputs unchanged. All functions are offline, including op9.
#[no_mangle]
pub unsafe extern "C" fn srl_hid_transform(
    action: u32,
    option: u32,
    input: *const u8,
    length: usize,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    if length > 4096
        || !valid(input, length, output, capacity, response)
        || (action != 5 && option != 0)
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let raw = data(input, length);
        let result = (|| -> Result<(Response, Vec<u8>), hid::Error> {
            let mut answer = Response::default();
            let mut bytes = Vec::new();
            match action {
                1 => {
                    let (s, n) = hid::status(raw)?;
                    bytes.extend([s, n[0], n[1]]);
                }
                2 if length >= 2 => answer.value = hid::challenge_crc(&raw[2..], &raw[..2])? as u64,
                3 if length >= 64 => bytes = hid::keepalive(&raw[64..], &raw[..64])?.to_vec(),
                4 if length == 0 => bytes = hid::status_request().to_vec(),
                5 if length == 0 && option <= 255 => {
                    bytes = hid::tracking_status(option as u8).to_vec()
                }
                6 => {
                    let usages = hid::top_level_usages(raw)?;
                    bytes.extend((usages.len() as u32).to_le_bytes());
                    for (p, u) in usages {
                        bytes.extend(p.to_le_bytes());
                        bytes.extend(u.to_le_bytes());
                    }
                }
                7 => answer.value = u64::from(hid::has_tracking_status_report(raw)?),
                8 => answer.value = u64::from(hid::valid_feature(raw)),
                9 if length == 0 => {
                    use sranipal_hid::sys::*;
                    for v in [DESCRIPTOR_SIZE, DESCRIPTOR, INFO, FEATURE, SERIAL] {
                        bytes.extend(v.to_le_bytes());
                    }
                }
                _ => return Err(hid::Error::Bounds),
            }
            answer.written = bytes.len();
            Ok((answer, bytes))
        })();
        let (answer, bytes) = match result {
            Ok(v) => v,
            Err(e) => return e as i32,
        };
        if bytes.len() > capacity {
            return 1;
        }
        if !bytes.is_empty() {
            std::ptr::copy_nonoverlapping(bytes.as_ptr(), output, bytes.len());
        }
        response.write(answer);
        0
    }))
    .unwrap_or(3)
}
/// Explicit node open, read-only unless writable=1. No reports sent.
/// # Safety
/// Node covers length bytes; Response is aligned and disjoint. No concurrent
/// mutation. Errors>=10 replace Response with errno and zero other fields.
#[no_mangle]
pub unsafe extern "C" fn srl_hid_open(
    node: *const u8,
    length: usize,
    writable: u32,
    response: *mut Response,
) -> i32 {
    if length > 64 || writable > 1 || !valid(node, length, std::ptr::null_mut(), 0, response) {
        return 1;
    }
    let Ok(node) = std::str::from_utf8(data(node, length)) else {
        return 1;
    };
    catch_unwind(AssertUnwindSafe(|| {
        let id = {
            let Ok(mut r) = registry().lock() else {
                return 3;
            };
            let Some(id) = r.last.checked_add(1) else {
                return 4;
            };
            r.last = id;
            id
        };
        let owner = match Device::open(System, node, writable == 1) {
            Ok(v) => v,
            Err(e) => return finish(Err(e), response),
        };
        let Ok(mut r) = registry().lock() else {
            return 3;
        };
        r.owners.insert(id, Arc::new(Mutex::new(Some(owner))));
        finish(
            Ok(Response {
                value: id,
                ..Default::default()
            }),
            response,
        )
    }))
    .unwrap_or(3)
}
/// Close waits for the active call, including a kernel-owned feature ioctl.
/// Retires the owner even if Linux close reports an error; never retries close.
/// # Safety
/// Response is aligned and writable with no concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_hid_close(handle: u64, response: *mut Response) -> i32 {
    if !valid(std::ptr::null(), 0, std::ptr::null_mut(), 0, response) {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let owner = {
            let Ok(mut r) = registry().lock() else {
                return 3;
            };
            r.owners.remove(&handle)
        };
        if let Some(owner) = owner {
            let mut guard = owner.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(mut device) = guard.take() {
                return finish(device.close().map(|_| Response::default()), response);
            }
        }
        finish(Ok(Response::default()), response)
    }))
    .unwrap_or(3)
}
/// Ops 0 open state, 1 descriptor, 2 require usage, 3 require feature, 4 serial,
/// 5 require physical port (expected NUL sysfs-root), 6 read, 7 send feature,
/// 8 read fixed 64-byte HTC information feature.
/// # Safety
/// Valid input/output buffers and separate aligned Response. No concurrent
/// mutation. Input/output may alias. Bounds checked before I/O; output data is
/// unchanged on failure. Error>=10 updates Response only. Kernel owns feature
/// ioctl timeout; deadline applies only to op6 using CLOCK_MONOTONIC seconds.
#[no_mangle]
pub unsafe extern "C" fn srl_hid_call(
    handle: u64,
    operation: u32,
    deadline: f64,
    input: *const u8,
    length: usize,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    let minimum = match operation {
        0 | 2 | 3 | 5 | 7 => 0,
        1 | 6 => 4096,
        4 => 255,
        8 => 64,
        _ => return 1,
    };
    if length > 4352
        || capacity < minimum
        || (!matches!(operation, 5 | 7) && length != 0)
        || (!deadline.is_finite() && operation == 6)
        || !valid(input, length, output, capacity, response)
    {
        return 1;
    }
    let raw = data(input, length);
    let port = if operation == 5 {
        let Some(split) = raw.iter().position(|b| *b == 0) else {
            return 1;
        };
        let (Ok(expected), Ok(root)) = (
            std::str::from_utf8(&raw[..split]),
            std::str::from_utf8(&raw[split + 1..]),
        ) else {
            return 1;
        };
        if root.is_empty() || root.contains('\0') || root.len() > 4096 {
            return 1;
        }
        Some((expected, root))
    } else {
        None
    };
    catch_unwind(AssertUnwindSafe(|| {
        let owner = {
            let Ok(r) = registry().lock() else {
                return 3;
            };
            let Some(owner) = r.owners.get(&handle) else {
                return 5;
            };
            owner.clone()
        };
        let Ok(mut guard) = owner.lock() else {
            return 3;
        };
        let Some(device) = guard.as_mut() else {
            return 5;
        };
        let result = (|| {
            let mut answer = Response::default();
            let mut bytes = Vec::new();
            match operation {
                0 => answer.value = u64::from(device.is_open()),
                1 => bytes = device.descriptor()?,
                2 => device.require_status_usage()?,
                3 => device.require_tracking_status_report()?,
                4 => bytes = device.serial()?,
                5 => {
                    let (expected, root) = port.unwrap();
                    device.require_port(expected, Path::new(root))?;
                }
                6 => {
                    if let Some(report) = device.read(deadline)? {
                        answer.flags = 1;
                        bytes = report;
                    }
                }
                7 => device.send_feature(raw)?,
                8 => bytes = device.eye_info()?.to_vec(),
                _ => unreachable!(),
            }
            if !bytes.is_empty() {
                std::ptr::copy_nonoverlapping(bytes.as_ptr(), output, bytes.len());
            }
            answer.written = bytes.len();
            Ok(answer)
        })();
        finish(result, response)
    }))
    .unwrap_or(3)
}
