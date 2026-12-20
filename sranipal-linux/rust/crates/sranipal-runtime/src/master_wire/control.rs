//! Context, parameter and module-information messages on the master port.
use super::{WireError, HEADER_BYTES, REPLY_HEADER_BYTES};

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum ControlOperation {
    Register,
    Destroy,
    GetBool,
    SetBool(u8),
    GetDouble,
    SetDouble(f64),
    GetCalibration,
    SetCalibration {
        handle: i32,
        point: Option<[f32; 3]>,
    },
    /// A well-formed set-structure request outside the calibration parameter range.
    UnsupportedCalibration,
    GetClock,
    ModuleInfo,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct ControlRequest {
    pub process_id: u32,
    pub sequence: u16,
    pub module_id: i16,
    pub parameter: i16,
    pub operation: ControlOperation,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum ControlReply {
    Empty,
    Bool(bool),
    Double(f64),
    Handle(i32),
    Clock([u32; 2]),
    ModuleInfo([u8; 20]),
}

impl ControlRequest {
    pub fn parse(packet: &[u8]) -> Result<Self, WireError> {
        let (header, body) = packet
            .split_at_checked(HEADER_BYTES)
            .ok_or(WireError::InvalidRequest)?;
        let word = |offset| u16::from_le_bytes([header[offset], header[offset + 1]]);
        let command = word(6);
        let parameter = word(10) as i16;
        let form = word(12);
        use ControlOperation::*;
        let operation = match (command, form, body.len()) {
            // Registration accepts the original clients' opaque version bytes.
            // The context API does not consume any fields following either header.
            (1, _, _) => Register,
            (2, _, _) => Destroy,
            (19, 0, 1) => GetBool,
            (20, 0, 1) => SetBool(body[0]),
            (19, 3, 8) => GetDouble,
            (20, 3, 8) => SetDouble(f64::from_le_bytes(body.try_into().unwrap())),
            (19, 4, 8) if parameter == 4 => GetCalibration,
            (19, 4, 8) => GetClock,
            (20, 4, n) => {
                let has_point = matches!(parameter, 7 | 10);
                let expected = if has_point { 16 } else { 4 };
                if n != expected {
                    return Err(WireError::InvalidRequest);
                }
                if (5..=12).contains(&parameter) {
                    let handle = i32::from_le_bytes(body[..4].try_into().unwrap());
                    let point = has_point.then(|| {
                        std::array::from_fn(|index| {
                            let offset = 4 + index * 4;
                            f32::from_le_bytes(body[offset..offset + 4].try_into().unwrap())
                        })
                    });
                    SetCalibration { handle, point }
                } else {
                    UnsupportedCalibration
                }
            }
            (21, _, 20) => ModuleInfo,
            _ => return Err(WireError::InvalidRequest),
        };
        Ok(Self {
            process_id: u32::from_le_bytes(header[..4].try_into().unwrap()),
            sequence: word(4),
            module_id: word(8) as i16,
            parameter,
            operation,
        })
    }

    pub fn reply_len(&self) -> usize {
        use ControlOperation::*;
        REPLY_HEADER_BYTES
            + match self.operation {
                GetBool => 1,
                GetDouble | GetCalibration | GetClock => 8,
                ModuleInfo => 20,
                _ => 0,
            }
    }

    /// Successful and failed getters carry the same fixed-size value. Only the
    /// requested reply prefix is written; validation errors leave it untouched.
    pub fn write_reply(
        &self,
        status: i32,
        value: ControlReply,
        out: &mut [u8],
    ) -> Result<usize, WireError> {
        let len = self.reply_len();
        let reply = out.get_mut(..len).ok_or(WireError::ShortOutput)?;
        let payload = &mut reply[REPLY_HEADER_BYTES..];
        use ControlOperation::*;
        match (self.operation, value) {
            (GetBool, ControlReply::Bool(value)) => payload[0] = u8::from(value),
            (GetDouble, ControlReply::Double(value)) => {
                payload.copy_from_slice(&value.to_le_bytes())
            }
            (GetCalibration, ControlReply::Handle(handle)) => {
                payload[..4].copy_from_slice(&handle.to_le_bytes());
                payload[4..].fill(0);
            }
            (GetClock, ControlReply::Clock([low, high])) => {
                payload[..4].copy_from_slice(&low.to_le_bytes());
                payload[4..].copy_from_slice(&high.to_le_bytes());
            }
            (ModuleInfo, ControlReply::ModuleInfo(record)) => payload.copy_from_slice(&record),
            (
                Register | Destroy | SetBool(_) | SetDouble(_) | SetCalibration { .. },
                ControlReply::Empty,
            ) => {}
            (UnsupportedCalibration, ControlReply::Empty) if status == 1 => {}
            _ => return Err(WireError::InvalidReply),
        }
        reply[..2].copy_from_slice(&self.sequence.to_le_bytes());
        reply[2..REPLY_HEADER_BYTES].copy_from_slice(&status.to_le_bytes());
        Ok(len)
    }
}

#[cfg(test)]
mod tests;
