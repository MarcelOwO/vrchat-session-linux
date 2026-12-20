use super::{boundary, code, copy_reply, overlaps, region};
use sranipal_runtime::master_wire::{ControlOperation, ControlReply, ControlRequest};
use std::slice;

// C operation tags are stable independently of the internal Rust enum.
#[repr(u16)]
enum Operation {
    Register = 1,
    Destroy = 2,
    GetBool = 3,
    SetBool = 4,
    GetDouble = 5,
    SetDouble = 6,
    GetCalibration = 7,
    SetCalibration = 8,
    UnsupportedCalibration = 9,
    GetClock = 10,
    ModuleInfo = 11,
}

#[repr(C)]
#[derive(Default)]
pub struct SrlSdkControlRequest {
    double_value: f64,
    process_id: u32,
    handle: i32,
    point: [f32; 3],
    sequence: u16,
    operation: u16,
    module_id: i16,
    parameter: i16,
    bool_value: u8,
    point_count: u8,
    reserved: u16,
}

#[repr(C)]
pub struct SrlSdkControlValue {
    double_value: f64,
    low: u32,
    high: u32,
    handle: i32,
    bool_value: u8,
    module_info: [u8; 20],
    reserved: [u8; 7],
}

impl From<ControlRequest> for SrlSdkControlRequest {
    fn from(request: ControlRequest) -> Self {
        let mut decoded = Self {
            process_id: request.process_id,
            sequence: request.sequence,
            module_id: request.module_id,
            parameter: request.parameter,
            ..Self::default()
        };
        decoded.operation = match request.operation {
            ControlOperation::Register => Operation::Register,
            ControlOperation::Destroy => Operation::Destroy,
            ControlOperation::GetBool => Operation::GetBool,
            ControlOperation::SetBool(value) => {
                decoded.bool_value = value;
                Operation::SetBool
            }
            ControlOperation::GetDouble => Operation::GetDouble,
            ControlOperation::SetDouble(value) => {
                decoded.double_value = value;
                Operation::SetDouble
            }
            ControlOperation::GetCalibration => Operation::GetCalibration,
            ControlOperation::SetCalibration { handle, point } => {
                decoded.handle = handle;
                if let Some(xyz) = point {
                    decoded.point = xyz;
                    decoded.point_count = 3;
                }
                Operation::SetCalibration
            }
            ControlOperation::UnsupportedCalibration => Operation::UnsupportedCalibration,
            ControlOperation::GetClock => Operation::GetClock,
            ControlOperation::ModuleInfo => Operation::ModuleInfo,
        } as u16;
        decoded
    }
}

// The caller has checked the input extent and pointer arithmetic.
unsafe fn parse(packet: *const u8, len: usize) -> Result<ControlRequest, i32> {
    if packet.is_null() {
        return Err(1);
    }
    ControlRequest::parse(slice::from_raw_parts(packet, len)).map_err(code)
}

#[no_mangle]
pub extern "C" fn srl_sdk_control_abi_version() -> u32 {
    1
}

/// # Safety
/// packet covers len readable bytes; out is aligned and writable for one
/// struct. The ranges must be disjoint. No pointers are retained.
#[no_mangle]
pub unsafe extern "C" fn srl_sdk_control_parse(
    packet: *const u8,
    len: usize,
    out: *mut SrlSdkControlRequest,
) -> i32 {
    boundary(|| {
        if overlaps(&region(packet, len)?, &region(out, 1)?) {
            return Err(1);
        }
        out.write(parse(packet, len)?.into());
        Ok(())
    })
}

/// # Safety
/// packet covers len readable bytes. A non-null value points to one aligned,
/// initialized struct. out covers cap writable bytes; needed points to one
/// aligned writable usize. Writable ranges must be disjoint from all other
/// ranges. out may be null with zero capacity. No pointers are retained.
#[no_mangle]
pub unsafe extern "C" fn srl_sdk_control_reply(
    packet: *const u8,
    len: usize,
    status: i32,
    value: *const SrlSdkControlValue,
    out: *mut u8,
    cap: usize,
    needed: *mut usize,
) -> i32 {
    boundary(|| {
        let output = region(out, cap)?;
        let size = region(needed, 1)?;
        let input = region(packet, len)?;
        let values = region(value, usize::from(!value.is_null()))?;
        if overlaps(&output, &size)
            || overlaps(&output, &input)
            || overlaps(&size, &input)
            || overlaps(&output, &values)
            || overlaps(&size, &values)
        {
            return Err(1);
        }
        let request = parse(packet, len)?;
        let value = value.as_ref();
        let reply = match request.operation {
            ControlOperation::GetBool => ControlReply::Bool(value.ok_or(1)?.bool_value != 0),
            ControlOperation::GetDouble => ControlReply::Double(value.ok_or(1)?.double_value),
            ControlOperation::GetCalibration => ControlReply::Handle(value.ok_or(1)?.handle),
            ControlOperation::GetClock => {
                let value = value.ok_or(1)?;
                ControlReply::Clock([value.low, value.high])
            }
            ControlOperation::ModuleInfo => ControlReply::ModuleInfo(value.ok_or(1)?.module_info),
            _ => ControlReply::Empty,
        };
        let mut encoded = [0u8; 26];
        let length = request
            .write_reply(status, reply, &mut encoded)
            .map_err(code)?;
        copy_reply(&encoded[..length], out, cap, needed)
    })
}

#[cfg(test)]
mod tests;
