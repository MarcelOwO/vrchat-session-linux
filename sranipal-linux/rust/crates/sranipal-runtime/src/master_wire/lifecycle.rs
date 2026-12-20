use super::{WireError, HEADER_BYTES, REPLY_HEADER_BYTES};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u16)]
pub enum LifecycleCommand {
    Create = 10,
    Initialize = 11,
    Start = 12,
    Stop = 13,
    Release = 14,
    Destroy = 15,
    Link = 16,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct LifecycleRequest {
    pub process_id: u32,
    pub sequence: u16,
    pub command: LifecycleCommand,
    /// Create and the single-module commands use the first signed word.
    /// Link uses all three for its source, destination and mode.
    pub fields: [i16; 3],
}

impl LifecycleRequest {
    pub fn parse(packet: &[u8]) -> Result<Self, WireError> {
        if packet.len() != HEADER_BYTES {
            return Err(WireError::InvalidRequest);
        }
        let word = |offset| u16::from_le_bytes([packet[offset], packet[offset + 1]]);
        let command = match word(6) {
            10 => LifecycleCommand::Create,
            11 => LifecycleCommand::Initialize,
            12 => LifecycleCommand::Start,
            13 => LifecycleCommand::Stop,
            14 => LifecycleCommand::Release,
            15 => LifecycleCommand::Destroy,
            16 => LifecycleCommand::Link,
            _ => return Err(WireError::InvalidRequest),
        };
        Ok(Self {
            process_id: u32::from_le_bytes([packet[0], packet[1], packet[2], packet[3]]),
            sequence: word(4),
            command,
            fields: std::array::from_fn(|index| word(8 + index * 2) as i16),
        })
    }

    pub fn reply_len(&self) -> usize {
        if self.command == LifecycleCommand::Create {
            REPLY_HEADER_BYTES + 4
        } else {
            REPLY_HEADER_BYTES
        }
    }

    /// Create replies carry the backend's signed handle even on failure.
    pub fn write_reply(
        &self,
        status: i32,
        created_id: i32,
        out: &mut [u8],
    ) -> Result<usize, WireError> {
        let len = self.reply_len();
        let reply = out.get_mut(..len).ok_or(WireError::ShortOutput)?;
        reply[..2].copy_from_slice(&self.sequence.to_le_bytes());
        reply[2..REPLY_HEADER_BYTES].copy_from_slice(&status.to_le_bytes());
        if self.command == LifecycleCommand::Create {
            reply[REPLY_HEADER_BYTES..].copy_from_slice(&created_id.to_le_bytes());
        }
        Ok(len)
    }
}
