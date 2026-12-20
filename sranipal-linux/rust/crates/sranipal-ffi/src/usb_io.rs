//! Serialized native USB owners. Caller pointers are never retained.
use sranipal_usb::{sys::System, Device, Error, Profile};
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
#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct Response {
    pub errno: i32,
    pub flags: u32,
    pub value: u64,
    pub written: usize,
}
fn range(pointer: usize, size: usize) -> Option<(usize, usize)> {
    if size > isize::MAX as usize || (size > 0 && pointer == 0) {
        None
    } else {
        pointer.checked_add(size).map(|end| (pointer, end))
    }
}
fn overlaps(a: (usize, usize), b: (usize, usize)) -> bool {
    a.0 < a.1 && b.0 < b.1 && a.0 < b.1 && b.0 < a.1
}
pub(super) fn valid(
    input: *const u8,
    length: usize,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> bool {
    if response.is_null() || !response.is_aligned() {
        return false;
    }
    let (Some(i), Some(o), Some(r)) = (
        range(input as usize, length),
        range(output as usize, capacity),
        range(response as usize, std::mem::size_of::<Response>()),
    ) else {
        return false;
    };
    !overlaps(i, r) && !overlaps(o, r)
}
pub(super) unsafe fn data<'a>(pointer: *const u8, length: usize) -> &'a [u8] {
    if length == 0 {
        &[]
    } else {
        std::slice::from_raw_parts(pointer, length)
    }
}
unsafe fn finish(result: std::result::Result<Response, Error>, response: *mut Response) -> i32 {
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
pub extern "C" fn srl_usb_io_abi_version() -> u32 {
    1
}
/// Explicitly opens one node after argument validation. Empty topology disables
/// the optional physical-port check. Profile 1 revision, 2 platform-service.
/// # Safety
/// Inputs cover their lengths; response is aligned, writable and disjoint from
/// inputs. No concurrent caller mutation. Invalid ABI leaves response unchanged.
#[no_mangle]
pub unsafe extern "C" fn srl_usb_io_open(
    profile: u32,
    node: *const u8,
    node_len: usize,
    topology: *const u8,
    topology_len: usize,
    response: *mut Response,
) -> i32 {
    if node_len > 64
        || topology_len > 64
        || !valid(node, node_len, std::ptr::null_mut(), 0, response)
        || !valid(topology, topology_len, std::ptr::null_mut(), 0, response)
    {
        return 1;
    }
    let profile = match profile {
        1 => Profile::Revision,
        2 => Profile::Platform,
        _ => return 1,
    };
    let (Ok(node), Ok(topology)) = (
        std::str::from_utf8(data(node, node_len)),
        std::str::from_utf8(data(topology, topology_len)),
    ) else {
        return 1;
    };
    catch_unwind(AssertUnwindSafe(|| {
        // Reserve a never-reused ID before any device operation, without holding
        // the registry mutex during a syscall.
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
        let owner = match Device::open(
            System,
            node,
            profile,
            if topology.is_empty() {
                None
            } else {
                Some(topology)
            },
        ) {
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
/// Retires an owner, waits for its current call, then closes it. Idempotent for
/// unknown/closed IDs. A call that already looked up this owner still observes
/// its closed state if it acquires the owner lock after this function.
#[no_mangle]
pub extern "C" fn srl_usb_io_close(handle: u64) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let owner = {
            let Ok(mut r) = registry().lock() else {
                return 3;
            };
            r.owners.remove(&handle)
        };
        if let Some(owner) = owner {
            let mut guard = owner.lock().unwrap_or_else(|e| e.into_inner());
            guard.take();
        }
        0
    }))
    .unwrap_or(3)
}
/// Operations: 0 status (40 bytes), 1 read info/2 query info (capacity >=512),
/// 3 ctrl1/4 legacy clock, 5 probe, 6 open/7 close channel (option channel),
/// 8 next unused, 9 read (option nonzero byte bound), 10 write (input bytes),
/// 11 Linux ABI layout (128 bytes, no owner required), 12/13 timed ctrl1/legacy
/// samples (24 bytes: LE host-before, host-after and device microseconds).
/// Read flags=1 means data, including a zero-length transfer; flags=0 timeout.
/// All syscall deadlines use CLOCK_MONOTONIC seconds. No automatic OUT retries.
/// # Safety
/// Valid input/output buffers and a separate aligned writable Response. Input
/// and output may alias; Response must not overlap either. No concurrent caller
/// buffer access. Invalid ABI/handle leaves both outputs unchanged. Operation
/// failures change Response only (errno, zeroed other fields). Capacity checks
/// occur before I/O. Device state may change on I/O failure; never blindly retry.
#[no_mangle]
pub unsafe extern "C" fn srl_usb_io_call(
    handle: u64,
    operation: u32,
    option: u32,
    deadline: f64,
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    let minimum = match operation {
        0 => 40,
        1 | 2 => 512,
        3..=8 | 10 => 0,
        9 if (1..=1024 * 1024).contains(&option) => option as usize,
        11 => 128,
        12 | 13 => 24,
        _ => return 1,
    };
    if input_len > 1024 * 1024
        || (operation != 10 && input_len != 0)
        || (operation == 10 && input_len == 0)
        || capacity < minimum
        || !valid(input, input_len, output, capacity, response)
        || (!matches!(operation, 0 | 8 | 11) && !deadline.is_finite())
        || (!matches!(operation, 6 | 7 | 9) && option != 0)
        || (matches!(operation, 6 | 7) && option >= 12)
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        if operation == 11 {
            let bytes: Vec<u8> = sranipal_usb::abi::layout()
                .into_iter()
                .flat_map(u64::to_le_bytes)
                .collect();
            std::ptr::copy_nonoverlapping(bytes.as_ptr(), output, bytes.len());
            return finish(
                Ok(Response {
                    written: bytes.len(),
                    ..Default::default()
                }),
                response,
            );
        }
        let owner = {
            let Ok(r) = registry().lock() else {
                return 3;
            };
            let Some(v) = r.owners.get(&handle) else {
                return 5;
            };
            v.clone()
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
                0 => {
                    answer.flags = u32::from(device.is_open());
                    for value in device.startup_status() {
                        bytes.extend(value.to_le_bytes());
                    }
                    let q = device.queue_status();
                    if q.is_some() {
                        answer.flags |= 2;
                    }
                    let q = q.unwrap_or_default();
                    for v in [q.transfers, q.bytes, q.timeouts] {
                        bytes.extend(v.to_le_bytes());
                    }
                }
                1 => bytes = device.read_info(deadline)?,
                2 => bytes = device.query_info(deadline)?,
                3 => answer.value = device.clock_ctrl1(deadline)?,
                4 => answer.value = device.clock_legacy(deadline)?,
                5 => answer.value = device.probe_clock(deadline)? as u64,
                6 | 7 => device.channel(option, operation == 6, deadline)?,
                8 => answer.value = device.next_unused_channel()? as u64,
                9 => {
                    if let Some(value) = device.read(deadline, Some(option as usize))? {
                        answer.flags = 1;
                        bytes = value;
                    }
                }
                10 => answer.value = device.write(data(input, input_len), deadline)? as u64,
                12 | 13 => {
                    use sranipal_usb::ClockMethod;
                    let method = if operation == 12 {
                        ClockMethod::Ctrl1
                    } else {
                        ClockMethod::Legacy
                    };
                    let sample = device.clock_sample(method, deadline)?;
                    for value in [sample.before, sample.after, sample.device] {
                        bytes.extend(value.to_le_bytes());
                    }
                }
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
