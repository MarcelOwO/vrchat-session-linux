//! ViveSR master-port module lifecycle, link, data and size messages.
//! Messages here exclude the nanomsg transport length and request identity.
//! Request descriptors can contain process-local addresses and padding. Only
//! the field ID is meaningful to the host; reply descriptors are rebuilt.
use std::mem::MaybeUninit;

mod control;
mod lifecycle;
pub use control::{ControlOperation, ControlReply, ControlRequest};
pub use lifecycle::{LifecycleCommand, LifecycleRequest};

const HEADER_BYTES: usize = 14;
const DESCRIPTOR_BYTES: usize = 24;
const REPLY_HEADER_BYTES: usize = 6;
pub const MAX_FIELDS: usize = 64;
pub const MAX_REQUEST_BYTES: usize = HEADER_BYTES + DESCRIPTOR_BYTES * MAX_FIELDS;
/// Maximum message body accepted by the SDK transport, excluding its 4-byte ID.
pub const MAX_REPLY_BYTES: usize = 27_600_000 - 4;

/// Field order and byte widths published by the six Linux tracking modules.
pub fn field_sizes(kind: i32) -> Option<&'static [usize]> {
    match kind {
        9 => Some(&[320_000, 4, 4]),
        10 => Some(&[108, 320_000, 4, 4]),
        11 => Some(&[20_000, 4, 4, 200]),
        12 => Some(&[24, 20_000, 4, 4]),
        14 => Some(&[120, 20_000, 4, 4]),
        15 => Some(&[240, 320_000, 4, 4]),
        _ => None,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WireError {
    InvalidRequest,
    InvalidReply,
    ShortOutput,
}

#[derive(Debug, PartialEq, Eq)]
pub struct MultiDataRequest {
    pub sequence: u16,
    pub module_id: u16,
    pub sizes_only: bool,
    pub fields: Vec<u16>,
}

pub enum MultiDataReply<'a> {
    /// A nonzero SDK result from either the size lookup or the data read.
    Status(i32),
    Sizes(&'a [u64]),
    Data(&'a [&'a [u8]]),
}

impl MultiDataRequest {
    pub fn parse(packet: &[u8]) -> Result<Self, WireError> {
        if packet.len() < HEADER_BYTES {
            return Err(WireError::InvalidRequest);
        }
        let word = |index| u16::from_le_bytes([packet[index], packet[index + 1]]);
        let sizes_only = match word(6) {
            17 => false,
            18 => true,
            _ => return Err(WireError::InvalidRequest),
        };
        let count = usize::from(word(10));
        if !(1..=MAX_FIELDS).contains(&count)
            || packet.len() != HEADER_BYTES + count * DESCRIPTOR_BYTES
        {
            return Err(WireError::InvalidRequest);
        }
        let fields = packet[HEADER_BYTES..]
            .as_chunks::<DESCRIPTOR_BYTES>()
            .0
            .iter()
            .map(|entry| u16::from_le_bytes([entry[2], entry[3]]))
            .collect();
        Ok(Self {
            sequence: word(4),
            module_id: word(8),
            sizes_only,
            fields,
        })
    }

    pub fn reply_len(&self, reply: &MultiDataReply<'_>) -> Result<usize, WireError> {
        let count = self.fields.len();
        if !(1..=MAX_FIELDS).contains(&count) {
            return Err(WireError::InvalidRequest);
        }
        let base = REPLY_HEADER_BYTES + DESCRIPTOR_BYTES * count;
        match reply {
            MultiDataReply::Status(status) if *status != 0 => Ok(REPLY_HEADER_BYTES),
            MultiDataReply::Sizes(sizes) if self.sizes_only && sizes.len() == count => Ok(base),
            MultiDataReply::Data(fields) if !self.sizes_only && fields.len() == count => {
                fields.iter().try_fold(base, |total, field| {
                    total
                        .checked_add(field.len())
                        .filter(|&length| length <= MAX_REPLY_BYTES)
                        .ok_or(WireError::InvalidReply)
                })
            }
            _ => Err(WireError::InvalidReply),
        }
    }

    /// Writes the complete reply, or leaves `out` untouched on any error.
    pub fn write_reply(
        &self,
        reply: &MultiDataReply<'_>,
        out: &mut [u8],
    ) -> Result<usize, WireError> {
        // MaybeUninit<u8> has the same layout as u8. The encoder below only
        // writes initialized bytes and leaves the original tail untouched.
        let out = unsafe { std::slice::from_raw_parts_mut(out.as_mut_ptr().cast(), out.len()) };
        self.write_reply_uninit(reply, out)
    }

    /// Initializes the complete reply prefix of a caller's output allocation.
    /// No prior initialization of the output storage is required.
    pub fn write_reply_uninit(
        &self,
        reply: &MultiDataReply<'_>,
        out: &mut [MaybeUninit<u8>],
    ) -> Result<usize, WireError> {
        let length = self.reply_len(reply)?;
        let out = out.get_mut(..length).ok_or(WireError::ShortOutput)?;
        out[..2].write_copy_of_slice(&self.sequence.to_le_bytes());
        if let MultiDataReply::Status(status) = reply {
            out[2..].write_copy_of_slice(&status.to_le_bytes());
            return Ok(length);
        }

        out[2..REPLY_HEADER_BYTES].fill(MaybeUninit::new(0));
        let (descriptors, mut payload) =
            out[REPLY_HEADER_BYTES..].split_at_mut(self.fields.len() * DESCRIPTOR_BYTES);
        for (index, (field_id, descriptor)) in self
            .fields
            .iter()
            .zip(descriptors.as_chunks_mut::<DESCRIPTOR_BYTES>().0)
            .enumerate()
        {
            let size = match reply {
                MultiDataReply::Sizes(sizes) => sizes[index],
                MultiDataReply::Data(fields) => {
                    let field = fields[index];
                    let (dest, tail) = payload.split_at_mut(field.len());
                    dest.write_copy_of_slice(field);
                    payload = tail;
                    field.len() as u64
                }
                MultiDataReply::Status(_) => unreachable!(),
            };
            descriptor.fill(MaybeUninit::new(0));
            descriptor[2..4].write_copy_of_slice(&field_id.to_le_bytes());
            descriptor[8..16].write_copy_of_slice(&size.to_le_bytes());
        }
        Ok(length)
    }
}

#[cfg(test)]
mod tests;
