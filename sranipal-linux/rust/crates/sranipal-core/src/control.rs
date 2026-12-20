//! Tobii command/reply codecs. No device writes, protocol negotiation policy or
//! calibration state transitions occur here. Canonical bridge integers are LE.
mod commands;
mod replies;
#[cfg(test)]
mod tests;
pub use commands::{authorize, command_payload, lens_from_ipd, point_from_htc};
pub use replies::{advanced_frequency_pairs, decode_reply, parse_tracker_uint32, tracker_record};

pub const MAX_PAYLOAD: usize = 1024 * 1024 - 26;
pub const MAX_BLOB: usize = 1024 * 1024 - 35;
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(i32)]
pub enum Error {
    Truncated = 10,
    Type = 11,
    Trailing = 12,
    Bounds = 13,
    Unsupported = 14,
    Descriptor = 15,
    Coordinate = 16,
    Frequency = 17,
    Selection = 18,
    Text = 19,
    Ascii = 20,
    Boolean = 21,
    Challenge = 22,
    Record = 23,
}
pub type Result<T> = std::result::Result<T, Error>;

pub(crate) struct Reader<'a> {
    rest: &'a [u8],
}
impl<'a> Reader<'a> {
    pub(crate) fn new(data: &'a [u8]) -> Result<Self> {
        if data.len() > MAX_PAYLOAD {
            return Err(Error::Bounds);
        }
        Ok(Self { rest: data })
    }
    pub(crate) fn take(&mut self, n: usize) -> Result<&'a [u8]> {
        if n > self.rest.len() {
            return Err(Error::Truncated);
        }
        let (v, rest) = self.rest.split_at(n);
        self.rest = rest;
        Ok(v)
    }
    fn be(&mut self) -> Result<u32> {
        Ok(u32::from_be_bytes(self.take(4)?.try_into().unwrap()))
    }
    pub(crate) fn le(&mut self) -> Result<u32> {
        Ok(u32::from_le_bytes(self.take(4)?.try_into().unwrap()))
    }
    fn float(&mut self) -> Result<f32> {
        Ok(f32::from_bits(self.le()?))
    }
    fn typed(&mut self, tag: u8, n: usize) -> Result<&'a [u8]> {
        let actual = self.take(1)?[0];
        let size = self.be()? as usize;
        if actual != tag || size != n {
            return Err(Error::Type);
        }
        self.take(n)
    }
    fn uint(&mut self) -> Result<u32> {
        Ok(u32::from_be_bytes(self.typed(2, 4)?.try_into().unwrap()))
    }
    fn descriptor(&mut self) -> Result<u32> {
        Ok(u32::from_be_bytes(self.typed(5, 4)?.try_into().unwrap()))
    }
    fn expect(&mut self, n: u32) -> Result<()> {
        if self.descriptor()? != n {
            Err(Error::Descriptor)
        } else {
            Ok(())
        }
    }
    fn fixed(&mut self) -> Result<f32> {
        Ok((i32::from_be_bytes(self.typed(3, 4)?.try_into().unwrap()) as f32) * (1.0 / 65536.0))
    }
    fn blob(&mut self, tag: u8, limit: usize) -> Result<&'a [u8]> {
        let actual = self.take(1)?[0];
        let size = self.be()?;
        let length = self.be()? as usize;
        if actual != tag || length > limit || size as u64 != length as u64 + 4 {
            return Err(Error::Type);
        }
        self.take(length)
    }
    pub(crate) fn finish(&self) -> Result<()> {
        if self.rest.is_empty() {
            Ok(())
        } else {
            Err(Error::Trailing)
        }
    }
}
fn typed(out: &mut Vec<u8>, tag: u8, value: &[u8]) {
    out.push(tag);
    out.extend((value.len() as u32).to_be_bytes());
    out.extend(value);
}
fn uint(out: &mut Vec<u8>, n: u32) {
    typed(out, 2, &n.to_be_bytes());
}
fn descriptor(out: &mut Vec<u8>, n: u32) {
    typed(out, 5, &n.to_be_bytes());
}
fn blob(out: &mut Vec<u8>, bytes: &[u8]) {
    out.push(0x15);
    out.extend((bytes.len() as u32 + 4).to_be_bytes());
    out.extend((bytes.len() as u32).to_be_bytes());
    out.extend(bytes);
}
fn vector(out: &mut Vec<u8>, values: &[u32]) {
    out.push(0x17);
    out.extend((values.len() as u32 * 4 + 4).to_be_bytes());
    out.extend((values.len() as u32).to_be_bytes());
    for v in values {
        out.extend(v.to_be_bytes());
    }
}
fn text(out: &mut Vec<u8>, bytes: &[u8]) {
    out.extend((bytes.len() as u32).to_le_bytes());
    out.extend(bytes);
}
fn cstring(bytes: &[u8], limit: usize) -> &[u8] {
    let bytes = &bytes[..bytes.len().min(limit)];
    let n = bytes.iter().position(|v| *v == 0).unwrap_or(bytes.len());
    &bytes[..n]
}
pub fn platform_stream(wire: u32) -> u32 {
    match wire {
        0x500 => 1,
        0x501 => 2,
        0x502 => 3,
        0x503 => 17,
        0x504 => 4,
        0x505 => 5,
        0x50a => 6,
        0x1770 => 7,
        0x506 => 8,
        0x50d => 9,
        0x507 => 10,
        0x508 => 12,
        0x509 => 14,
        0x50b => 15,
        0x50c => 16,
        _ => 0,
    }
}
