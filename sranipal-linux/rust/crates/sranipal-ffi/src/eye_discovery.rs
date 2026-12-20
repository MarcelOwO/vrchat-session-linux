//! Read-only eye device inventory and pure selection. Inventory rows are passed
//! synchronously to a visitor so a single scan suffices regardless of row count.
use super::usb_io::{data, valid, Response};
use sranipal_usb::discovery::{self, Error, HidCandidate, UsbCandidate};
use std::{
    ffi::{c_void, OsStr},
    os::unix::ffi::OsStrExt,
    panic::{catch_unwind, AssertUnwindSafe},
    path::Path,
    ptr,
};

const MAX_PACKET: usize = 32 * 1024 * 1024;
const MAX_PATH: usize = 4096;
const NONE: u32 = u32::MAX;
type Visitor = unsafe extern "C" fn(*const u8, usize, *mut c_void) -> i32;

fn error(e: Error, reply: &mut Response) -> i32 {
    match e {
        Error::NotFound => 21,
        Error::Ambiguous(count) => {
            reply.value = count as u64;
            22
        }
        Error::InvalidTopology => 10,
        Error::InventoryLimit => 23,
        Error::Io(errno) => {
            reply.errno = errno;
            12
        }
    }
}

fn path(raw: &[u8]) -> Option<&Path> {
    (!raw.contains(&0)).then(|| Path::new(OsStr::from_bytes(raw)))
}

fn put(row: &mut Vec<u8>, field: &str) {
    row.extend((field.len() as u32).to_le_bytes());
    row.extend(field.as_bytes());
}

struct Packet<'a>(&'a [u8]);

impl<'a> Packet<'a> {
    fn word(&mut self) -> Option<u32> {
        let (head, rest) = self.0.split_at_checked(4)?;
        self.0 = rest;
        Some(u32::from_le_bytes(head.try_into().ok()?))
    }
    fn optional_field(&mut self) -> Option<Option<&'a str>> {
        let size = self.word()?;
        if size == NONE {
            return Some(None);
        }
        let (field, rest) = self.0.split_at_checked(size as usize)?;
        self.0 = rest;
        Some(Some(std::str::from_utf8(field).ok()?))
    }
    fn field(&mut self) -> Option<&'a str> {
        self.optional_field()?
    }
}

#[no_mangle]
pub extern "C" fn srl_eye_discovery_abi_version() -> u32 {
    1
}

/// Visit a complete snapshot. Kinds 1/2/3 use a sysfs root; 4 uses the
/// class/hidraw directory. Records contain length-prefixed UTF8 strings.
/// # Safety
/// Root and response must cover their indicated extents and be disjoint.
/// The live visitor/context must follow the row lifetime in the public header.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_inventory(
    kind: u32,
    root: *const u8,
    size: usize,
    visitor: Option<Visitor>,
    context: *mut c_void,
    response: *mut Response,
) -> i32 {
    if !(1..=4).contains(&kind)
        || size > MAX_PATH
        || !valid(root, size, ptr::null_mut(), 0, response)
    {
        return 1;
    }
    let (Some(visit), Some(root)) = (visitor, path(data(root, size))) else {
        return 1;
    };
    catch_unwind(AssertUnwindSafe(|| {
        let mut reply = Response::default();
        let mut row = Vec::new();
        let mut emit = |fields: &[&str]| -> bool {
            row.clear();
            for field in fields {
                put(&mut row, field);
            }
            if visit(row.as_ptr(), row.len(), context) != 0 {
                return false;
            }
            reply.value += 1;
            true
        };
        let scan = match kind {
            1 => discovery::discover_usb(root).map(|items| {
                items
                    .into_iter()
                    .all(|c| emit(&[&c.sysfs_name, &c.device_node, &c.topology]))
            }),
            2 | 3 => discovery::discover_hid(root, kind == 3)
                .map(|items| items.into_iter().all(|c| emit(&[&c.node, &c.usb_topology]))),
            4 => discovery::discover_control_nodes(root)
                .map(|items| items.into_iter().all(|node| emit(&[&node]))),
            _ => unreachable!(),
        };
        let code = match scan {
            Ok(true) => 0,
            Ok(false) => 7,
            Err(e) => error(e, &mut reply),
        };
        response.write(reply);
        code
    }))
    .unwrap_or(3)
}

fn select(kind: u32, data: &[u8]) -> Option<Result<usize, Error>> {
    let mut p = Packet(data);
    let exact = p.optional_field()?;
    let hub = p.optional_field()?;
    let count = p.word()? as usize;
    // Each required field occupies at least four input bytes. Do not reserve
    // an untrusted count before checking that its fields exist in the packet.
    if count > discovery::MAX_ENTRIES || count > p.0.len() / if kind == 1 { 12 } else { 8 } {
        return None;
    }
    let result = if kind == 1 {
        let mut items = Vec::new();
        for _ in 0..count {
            items.push(UsbCandidate {
                sysfs_name: p.field()?.into(),
                device_node: p.field()?.into(),
                topology: p.field()?.into(),
            });
        }
        discovery::select_usb(&items, exact, hub)
    } else {
        let mut items = Vec::new();
        for _ in 0..count {
            items.push(HidCandidate {
                node: p.field()?.into(),
                usb_topology: p.field()?.into(),
            });
        }
        discovery::select_hid(&items, exact, hub)
    };
    p.0.is_empty().then_some(result)
}

/// Select exactly one candidate. Successful Response.value indexes the input.
/// # Safety
/// Input covers size; response must be disjoint, aligned and writable.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_select(
    kind: u32,
    input: *const u8,
    size: usize,
    response: *mut Response,
) -> i32 {
    if !(1..=2).contains(&kind)
        || size > MAX_PACKET
        || !valid(input, size, ptr::null_mut(), 0, response)
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let mut reply = Response::default();
        let code = match select(kind, data(input, size)) {
            None => return 1,
            Some(Ok(index)) => {
                reply.value = index as u64;
                0
            }
            Some(Err(e)) => error(e, &mut reply),
        };
        response.write(reply);
        code
    }))
    .unwrap_or(3)
}

/// Check a hub (1), compute common ancestry (2), or read nearest HTC USB port (3, or 4 for exact VIVE Pro).
/// # Safety
/// Input and output cover their extents; they may alias. Response is separate
/// and aligned. No concurrent buffer access, and no pointers retained.
#[no_mangle]
pub unsafe extern "C" fn srl_eye_topology(
    op: u32,
    input: *const u8,
    size: usize,
    output: *mut u8,
    capacity: usize,
    response: *mut Response,
) -> i32 {
    if !(1..=4).contains(&op)
        || size > MAX_PACKET
        || capacity > MAX_PACKET
        || (op >= 3 && size > MAX_PATH)
        || !valid(input, size, output, capacity, response)
    {
        return 1;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let raw = data(input, size);
        let mut reply = Response::default();
        let mut code = 0;
        let result = match op {
            1 => {
                let Ok(hub) = std::str::from_utf8(raw) else {
                    return 1;
                };
                if !discovery::valid_hub(hub) {
                    code = 10;
                }
                None
            }
            2 => {
                let mut p = Packet(raw);
                let (Some(a), Some(b)) = (p.field(), p.field()) else {
                    return 1;
                };
                if !p.0.is_empty() {
                    return 1;
                }
                match discovery::relationship(a, b) {
                    Ok(result) => result,
                    Err(e) => {
                        code = error(e, &mut reply);
                        None
                    }
                }
            }
            3 | 4 => {
                let Some(device) = path(raw) else {
                    return 1;
                };
                match discovery::htc_usb_port(device, op == 4) {
                    Ok(port) => port.map(|v| (v, 0)),
                    Err(e) => {
                        reply.errno = e.raw_os_error().unwrap_or(5);
                        code = 12;
                        None
                    }
                }
            }
            _ => unreachable!(),
        };
        if let Some((prefix, distance)) = result {
            reply.written = prefix.len();
            if capacity < reply.written {
                code = 6;
            } else {
                reply.flags = 1;
                reply.value = distance as u64;
                if !prefix.is_empty() {
                    ptr::copy_nonoverlapping(prefix.as_ptr(), output, prefix.len());
                }
            }
        }
        response.write(reply);
        code
    }))
    .unwrap_or(3)
}
