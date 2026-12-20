//! Stateless C boundary for module requests on the ViveSR master port.
mod control;
mod lifecycle;

use crate::model::boundary;
use sranipal_runtime::master_wire::{
    MultiDataReply, MultiDataRequest, WireError, MAX_FIELDS, MAX_REPLY_BYTES, MAX_REQUEST_BYTES,
};
use std::{
    mem::{size_of, MaybeUninit},
    ops::Range,
    slice,
};

#[repr(C)]
pub struct SrlSdkOutputRequest {
    sequence: u16,
    module_id: u16,
    command: u16,
    count: u16,
    fields: [u16; MAX_FIELDS],
}

#[repr(C)]
pub struct SrlSdkOutputField {
    data: *const u8,
    length: u64,
}

fn region<T>(ptr: *const T, count: usize) -> Result<Range<usize>, i32> {
    if !ptr.is_aligned() || (count != 0 && ptr.is_null()) {
        return Err(1);
    }
    let len = count
        .checked_mul(size_of::<T>())
        .filter(|&v| v <= isize::MAX as usize)
        .ok_or(1)?;
    let start = ptr as usize;
    Ok(start..start.checked_add(len).ok_or(1)?)
}

fn overlaps(first: &Range<usize>, second: &Range<usize>) -> bool {
    !first.is_empty() && !second.is_empty() && first.start < second.end && second.start < first.end
}

// Prior validation guarantees disjoint writable output and size ranges.
unsafe fn copy_reply(
    bytes: &[u8],
    out: *mut u8,
    cap: usize,
    needed: *mut usize,
) -> Result<(), i32> {
    needed.write(bytes.len());
    if out.is_null() {
        return Ok(());
    }
    if cap < bytes.len() {
        return Err(2);
    }
    std::ptr::copy_nonoverlapping(bytes.as_ptr(), out, bytes.len());
    Ok(())
}

fn code(error: WireError) -> i32 {
    match error {
        WireError::ShortOutput => 2,
        WireError::InvalidRequest | WireError::InvalidReply => 1,
    }
}

// The caller provides len readable bytes. An oversized packet is rejected before reading.
unsafe fn parse_request(packet: *const u8, len: usize) -> Result<MultiDataRequest, i32> {
    if packet.is_null() || len > MAX_REQUEST_BYTES {
        return Err(1);
    }
    MultiDataRequest::parse(slice::from_raw_parts(packet, len)).map_err(code)
}

#[no_mangle]
pub extern "C" fn srl_sdk_output_abi_version() -> u32 {
    1
}

/// # Safety
/// packet covers len initialized immutable bytes; out covers one aligned writable
/// result, disjoint from packet. No caller pointers are retained.
#[no_mangle]
pub unsafe extern "C" fn srl_sdk_output_parse(
    packet: *const u8,
    len: usize,
    out: *mut SrlSdkOutputRequest,
) -> i32 {
    boundary(|| {
        if overlaps(&region(packet, len)?, &region(out, 1)?) {
            return Err(1);
        }
        let request = parse_request(packet, len)?;
        let count = request.fields.len();
        let mut fields = [0; MAX_FIELDS];
        fields[..count].copy_from_slice(&request.fields);
        out.write(SrlSdkOutputRequest {
            sequence: request.sequence,
            module_id: request.module_id,
            command: if request.sizes_only { 18 } else { 17 },
            count: count as u16,
            fields,
        });
        Ok(())
    })
}

/// # Safety
/// All declared inputs must be readable for the call. For status 0, fields covers
/// count aligned descriptors. For data replies each nonempty field points to
/// length initialized bytes. out covers cap writable bytes; needed is one aligned
/// writable usize. Output ranges are disjoint from each other and all inputs.
/// No concurrent mutation or retained pointers.
#[no_mangle]
pub unsafe extern "C" fn srl_sdk_output_reply(
    packet: *const u8,
    len: usize,
    status: i32,
    fields: *const SrlSdkOutputField,
    count: usize,
    out: *mut u8,
    cap: usize,
    needed: *mut usize,
) -> i32 {
    boundary(|| {
        let output = region(out, cap)?;
        let size = region(needed, 1)?;
        let input_conflict =
            |input: &Range<usize>| overlaps(input, &output) || overlaps(input, &size);
        if overlaps(&output, &size)
            || input_conflict(&region(packet, len)?)
            || count > MAX_FIELDS
            || input_conflict(&region(fields, count)?)
        {
            return Err(1);
        }
        let request = parse_request(packet, len)?;
        let mut sizes = [0u64; MAX_FIELDS];
        let mut slices: [&[u8]; MAX_FIELDS] = [&[]; MAX_FIELDS];
        let reply = if status != 0 {
            if count != 0 || !fields.is_null() {
                return Err(1);
            }
            MultiDataReply::Status(status)
        } else {
            if count != request.fields.len() {
                return Err(1);
            }
            for (i, field) in slice::from_raw_parts(fields, count).iter().enumerate() {
                if request.sizes_only {
                    if !field.data.is_null() {
                        return Err(1);
                    }
                    sizes[i] = field.length;
                } else if field.length != 0 {
                    let n = usize::try_from(field.length).map_err(|_| 1)?;
                    if n > MAX_REPLY_BYTES || input_conflict(&region(field.data, n)?) {
                        return Err(1);
                    }
                    slices[i] = slice::from_raw_parts(field.data, n);
                }
            }
            if request.sizes_only {
                MultiDataReply::Sizes(&sizes[..count])
            } else {
                MultiDataReply::Data(&slices[..count])
            }
        };
        let length = request.reply_len(&reply).map_err(code)?;
        if out.is_null() {
            needed.write(length);
            return Ok(());
        }
        if cap < length {
            needed.write(length);
            return Err(2);
        }
        let buffer = slice::from_raw_parts_mut(out.cast::<MaybeUninit<u8>>(), length);
        request.write_reply_uninit(&reply, buffer).map_err(code)?;
        needed.write(length);
        Ok(())
    })
}

#[cfg(test)]
mod tests;
