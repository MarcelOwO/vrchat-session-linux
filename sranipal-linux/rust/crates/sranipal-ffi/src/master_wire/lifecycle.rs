use super::{boundary, code, copy_reply, overlaps, region};
use sranipal_runtime::master_wire::LifecycleRequest;
use std::slice;

#[repr(C)]
pub struct SrlSdkLifecycleRequest {
    process_id: u32,
    sequence: u16,
    command: u16,
    module: i16,
    destination: i16,
    mode: i16,
    reserved: u16,
}

unsafe fn parse(packet: *const u8, len: usize) -> Result<LifecycleRequest, i32> {
    if packet.is_null() || len != 14 {
        return Err(1);
    }
    LifecycleRequest::parse(slice::from_raw_parts(packet, len)).map_err(code)
}

#[no_mangle]
pub extern "C" fn srl_sdk_lifecycle_abi_version() -> u32 {
    1
}

/// # Safety
/// The input covers len readable bytes; out covers one aligned writable
/// struct. Input and output must be disjoint. No pointers are retained.
#[no_mangle]
pub unsafe extern "C" fn srl_sdk_lifecycle_parse(
    packet: *const u8,
    len: usize,
    out: *mut SrlSdkLifecycleRequest,
) -> i32 {
    boundary(|| {
        if overlaps(&region(packet, len)?, &region(out, 1)?) {
            return Err(1);
        }
        let request = parse(packet, len)?;
        let [module, destination, mode] = request.fields;
        out.write(SrlSdkLifecycleRequest {
            process_id: request.process_id,
            sequence: request.sequence,
            command: request.command as u16,
            module,
            destination,
            mode,
            reserved: 0,
        });
        Ok(())
    })
}

/// # Safety
/// packet covers len readable bytes, out covers cap writable bytes, and
/// needed covers one aligned writable usize. All ranges must be disjoint.
/// out may be null with zero capacity. No pointers are retained.
#[no_mangle]
pub unsafe extern "C" fn srl_sdk_lifecycle_reply(
    packet: *const u8,
    len: usize,
    status: i32,
    created_module: i32,
    out: *mut u8,
    cap: usize,
    needed: *mut usize,
) -> i32 {
    boundary(|| {
        let input = region(packet, len)?;
        let output = region(out, cap)?;
        let size = region(needed, 1)?;
        if overlaps(&input, &output) || overlaps(&input, &size) || overlaps(&output, &size) {
            return Err(1);
        }
        let request = parse(packet, len)?;
        // C callers may supply uninitialized storage. Encode the whole small
        // reply before copying to it, and preserve it on validation failures.
        let mut encoded = [0u8; 10];
        let length = request
            .write_reply(status, created_module, &mut encoded)
            .map_err(code)?;
        copy_reply(&encoded[..length], out, cap, needed)
    })
}

#[cfg(test)]
mod tests;
