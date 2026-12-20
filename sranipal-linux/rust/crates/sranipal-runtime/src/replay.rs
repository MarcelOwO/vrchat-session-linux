//! Offline capture format: 16-byte header `SRLREPL1`, LE record-size=320032,
//! LE count (1..1_000_000). Each record: <IIQQII> camera sequence, device
//! sequence, host ns, device ns, source, flags (bit 0: device ns available),
//! followed by 320000 raw camera bytes. No model outputs are stored.
use crate::{facial::Source, Error, Result};
use sranipal_v4l2::Frame;
use std::{fs::File, io::Read, path::Path};
pub const RECORD_BYTES: u32 = 320032;
pub struct Replay<R: Read> {
    reader: R,
    remaining: u32,
    closed: bool,
}
impl<R: Read> Replay<R> {
    pub fn new(mut reader: R) -> Result<Self> {
        let mut header = [0; 16];
        reader.read_exact(&mut header)?;
        let size = u32::from_le_bytes(header[8..12].try_into().unwrap());
        let count = u32::from_le_bytes(header[12..].try_into().unwrap());
        if &header[..8] != b"SRLREPL1" || size != RECORD_BYTES || count == 0 || count > 1_000_000 {
            return Err(Error::Invalid("invalid facial replay header"));
        }
        Ok(Self {
            reader,
            remaining: count,
            closed: false,
        })
    }
}
impl Replay<File> {
    pub fn open(path: &Path) -> Result<Self> {
        let file = File::open(path)?;
        if !file.metadata()?.is_file() {
            return Err(Error::Invalid("replay must be a regular file"));
        }
        let replay = Self::new(file)?;
        if replay.reader.metadata()?.len()
            != 16 + u64::from(replay.remaining) * u64::from(RECORD_BYTES)
        {
            return Err(Error::Invalid(
                "replay size does not match its record count",
            ));
        }
        Ok(replay)
    }
}
impl<R: Read> Source for Replay<R> {
    fn read(&mut self) -> Result<Option<Frame>> {
        if self.closed {
            return Err(Error::Closed);
        }
        if self.remaining == 0 {
            let mut extra = [0];
            if self.reader.read(&mut extra)? != 0 {
                return Err(Error::Invalid("trailing replay bytes"));
            }
            return Ok(None);
        }
        let mut h = [0; 32];
        self.reader.read_exact(&mut h)?;
        let u32_at = |i| u32::from_le_bytes(h[i..i + 4].try_into().unwrap());
        let u64_at = |i| u64::from_le_bytes(h[i..i + 8].try_into().unwrap());
        let flags = u32_at(28);
        if flags & !1 != 0 || u32_at(24) > 2 {
            return Err(Error::Invalid("invalid replay frame metadata"));
        }
        let mut pixels = vec![0; 320000];
        self.reader.read_exact(&mut pixels)?;
        self.remaining -= 1;
        Ok(Some(Frame {
            sequence: u32_at(0),
            device_sequence: u32_at(4),
            host_ns: u64_at(8),
            device_ns: if flags & 1 != 0 {
                Some(u64_at(16))
            } else {
                None
            },
            source: u32_at(24),
            pixels,
        }))
    }
    fn close(&mut self) -> Result<()> {
        self.closed = true;
        Ok(())
    }
    fn info(&self) -> serde_json::Value {
        serde_json::json!({"mode":"replay","remaining":self.remaining})
    }
}
#[cfg(test)]
mod tests;
