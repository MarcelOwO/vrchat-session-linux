use super::usb_io::{data, valid, Response};
use sranipal_v4l2::{sys::System, Candidate, Device, Error};
use std::{
    collections::HashMap,
    panic::{catch_unwind, AssertUnwindSafe},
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
unsafe fn finish(result: Result<Response, Error>, response: *mut Response) -> i32 {
    match result {
        Ok(r) => {
            response.write(r);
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
pub(super) fn candidate(raw: &[u8]) -> Option<Candidate> {
    let values = raw
        .split(|b| *b == 0)
        .map(std::str::from_utf8)
        .collect::<Result<Vec<_>, _>>()
        .ok()?;
    let [node, interface, usb, name, index, serial, sysfs] = values.as_slice() else {
        return None;
    };
    let serial = if *serial == "-" {
        None
    } else {
        if serial.len() % 2 != 0
            || serial.len() > 8192
            || !serial.bytes().all(|b| b.is_ascii_hexdigit())
        {
            return None;
        }
        Some(
            (0..serial.len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&serial[i..i + 2], 16))
                .collect::<Result<Vec<_>, _>>()
                .ok()?,
        )
    };
    Some(Candidate {
        node: node.to_string(),
        interface: interface.into(),
        usb_id: if usb.is_empty() {
            None
        } else {
            Some(usb.to_string())
        },
        name: name.to_string(),
        index: if *index == "-" {
            None
        } else {
            Some(index.parse().ok()?)
        },
        serial,
        sysfs: sysfs.into(),
    })
}
#[no_mangle]
pub extern "C" fn srl_v4l2_abi_version() -> u32 {
    1
}
/// Offline ioctl numbers for comparison against installed Linux headers.
/// # Safety
/// Output covers exactly nine aligned u64 values, with no concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_v4l2_ioctls(output: *mut u64, count: usize) -> i32 {
    if output.is_null() || !output.is_aligned() || count != 9 {
        return 1;
    }
    use sranipal_v4l2::sys::*;
    let values = [
        QUERYCAP, S_FMT, REQBUFS, QUERYBUF, QBUF, DQBUF, STREAMON, STREAMOFF, G_PARM,
    ];
    std::ptr::copy_nonoverlapping(values.as_ptr(), output, 9);
    0
}
/// Open/verify identity and QUERYCAP only, no format/queue/stream changes.
/// # Safety
/// Input <=20000 bytes, Response aligned/disjoint, no concurrent mutation.
/// Seven NUL-separated UTF8 fields: node, interface, USB ID (empty=None), name,
/// index ('-'=None), serial hex ('-'=None), sysfs root. No pointers retained.
#[no_mangle]
pub unsafe extern "C" fn srl_v4l2_open(
    input: *const u8,
    length: usize,
    response: *mut Response,
) -> i32 {
    if length > 20000 || !valid(input, length, std::ptr::null_mut(), 0, response) {
        return 1;
    }
    let Some(candidate) = candidate(data(input, length)) else {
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
        let device = match Device::open(System, &candidate) {
            Ok(d) => d,
            Err(e) => return finish(Err(e), response),
        };
        let Ok(mut r) = registry().lock() else {
            return 3;
        };
        r.owners.insert(id, Arc::new(Mutex::new(Some(device))));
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
/// Ops0 snapshot80,1 borrowed fd,2 prepare,3 start,4 read320032,5 stop,
/// 6 release mappings,7 reported FPS,8 sensor snapshot96.
/// Timeout0 except op4 finite(0,86400].
/// # Safety
/// Output and Response writable and disjoint; no concurrent buffer mutation.
/// The borrowed fd is for serialized legacy sensor controls only: caller must
/// exclude all capture/close calls while borrowing, and must never close it.
/// Bounds precede I/O; error leaves output unchanged. Errors>=10 set Response.
#[no_mangle]
pub unsafe extern "C" fn srl_v4l2_call(
    handle: u64,
    op: u32,
    timeout: f64,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    let minimum = match op {
        0 => 80,
        4 => 320032,
        8 => 96,
        1..=7 => 0,
        _ => return 1,
    };
    if capacity < minimum
        || !timeout.is_finite()
        || (op == 4 && (timeout <= 0.0 || timeout > 86400.0))
        || (op != 4 && timeout != 0.0)
        || !valid(std::ptr::null(), 0, output, capacity, response)
    {
        return 1;
    }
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
        let Some(d) = guard.as_mut() else {
            return 5;
        };
        let result = (|| {
            if d.controls_owned() && matches!(op, 1 | 2 | 3 | 5 | 6) {
                return Err(Error {
                    kind: sranipal_v4l2::Kind::State,
                    errno: 0,
                });
            }
            let mut raw = Vec::new();
            let mut answer = Response::default();
            match op {
                0 => {
                    for v in [
                        d.state as u32,
                        u32::from(d.streaming()),
                        d.stride as u32,
                        d.buffers() as u32,
                        d.stats.sequence,
                        u32::from(d.stats.last.is_some()),
                        d.stats.last.unwrap_or(0),
                        0,
                    ] {
                        raw.extend(v.to_le_bytes());
                    }
                    for v in [
                        d.stats.damaged,
                        d.stats.short,
                        d.stats.missing,
                        d.stats.superseded,
                        d.stats.discontinuities,
                    ] {
                        raw.extend(v.to_le_bytes());
                    }
                    raw.extend(d.stats.age_ms.unwrap_or(f64::NAN).to_le_bytes());
                }
                1 => answer.value = d.borrow_fd()? as u64,
                2 => d.prepare()?,
                3 => d.start()?,
                4 => {
                    let frame = d.read(timeout)?;
                    raw.extend(frame.sequence.to_le_bytes());
                    raw.extend(frame.device_sequence.to_le_bytes());
                    raw.extend(frame.host_ns.to_le_bytes());
                    raw.extend(frame.device_ns.unwrap_or(0).to_le_bytes());
                    raw.extend(u32::from(frame.device_ns.is_some()).to_le_bytes());
                    raw.extend(frame.source.to_le_bytes());
                    raw.extend(frame.pixels);
                }
                5 => d.stop()?,
                6 => d.release_buffers()?,
                7 => {
                    if let Some(fps) = d.fps() {
                        answer.flags = 1;
                        answer.value = fps.to_bits();
                    }
                }
                8 => {
                    let s = &d.sensor_status;
                    let start = s.start.as_ref();
                    for v in [
                        u32::from(s.managed),
                        s.unit,
                        s.length,
                        s.registers_done,
                        s.operation,
                        s.argument,
                        u32::from(s.packing.is_some()),
                        u32::from(s.packing.unwrap_or(false)),
                        u32::from(start.is_some()),
                        start.map_or(0, |x| x.last_marker as u32),
                        start.map_or(0, |x| x.writes),
                        start.map_or(0, |x| x.reads),
                        s.error.map_or(0, |e| e.kind as u32),
                        s.error.map_or(0, |e| e.errno as u32),
                        s.cleanup_error.map_or(0, |e| e.kind as u32),
                        s.cleanup_error.map_or(0, |e| e.errno as u32),
                        s.error_operation,
                        s.error_argument,
                        0,
                        0,
                    ] {
                        raw.extend(v.to_le_bytes());
                    }
                    raw.extend(s.queries.to_le_bytes());
                    raw.extend(s.waits.to_le_bytes());
                }
                _ => unreachable!(),
            }
            if !raw.is_empty() {
                std::ptr::copy_nonoverlapping(raw.as_ptr(), output, raw.len());
            }
            answer.written = raw.len();
            Ok(answer)
        })();
        finish(result, response)
    }))
    .unwrap_or(3)
}
/// Native sensor/capture transaction. Flags configure1,enable-only2,packing4.
/// Failed initialization closes resources and preserves diagnostics at op8;
/// caller must still retire the owner with close. No manual phase calls after
/// managed initialization. Identities/descriptors are checked before controls.
/// # Safety
/// Response aligned/writable, no concurrent access. No pointers retained.
#[no_mangle]
pub unsafe extern "C" fn srl_v4l2_start_facial(
    handle: u64,
    flags: u32,
    response: *mut Response,
) -> i32 {
    if flags & !7 != 0 || !valid(std::ptr::null(), 0, std::ptr::null_mut(), 0, response) {
        return 1;
    }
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
        let Some(d) = guard.as_mut() else {
            return 5;
        };
        finish(d.start_facial(flags).map(|_| Response::default()), response)
    }))
    .unwrap_or(3)
}
/// Wait for current operation, retire owner once even if cleanup fails.
/// # Safety
/// Response aligned/writable, no concurrent access.
#[no_mangle]
pub unsafe extern "C" fn srl_v4l2_close(handle: u64, response: *mut Response) -> i32 {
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
            if let Some(mut d) = guard.take() {
                return finish(d.close().map(|_| Response::default()), response);
            }
        }
        finish(Ok(Response::default()), response)
    }))
    .unwrap_or(3)
}
