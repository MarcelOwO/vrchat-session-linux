//! Bounded Tobii inner messages and explicit USB envelope profiles.
//! Pure byte handling: never opens a device, allocates a channel, or retries I/O.
pub mod broker;
pub const MAX_MESSAGE: usize = 1024 * 1024;
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    Size,
    Prefix,
    TruncatedService,
    TruncatedUsb,
    Channel,
    Allocation,
}
fn extend(buffer: &mut Vec<u8>, data: &[u8]) -> Result<(), Error> {
    buffer
        .try_reserve(data.len())
        .map_err(|_| Error::Allocation)?;
    buffer.extend_from_slice(data);
    Ok(())
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Message {
    pub words: [u32; 5],
    pub payload: Vec<u8>,
}
impl Message {
    pub fn decode(raw: &[u8]) -> Result<Self, Error> {
        if !(24..=MAX_MESSAGE).contains(&raw.len()) {
            return Err(Error::Size);
        }
        let length = u32::from_be_bytes(raw[20..24].try_into().unwrap()) as usize;
        if length != raw.len() - 24 {
            return Err(Error::Size);
        }
        if length != 0 && (length < 2 || raw[24..26] != [0, 0]) {
            return Err(Error::Prefix);
        }
        let words =
            std::array::from_fn(|i| u32::from_be_bytes(raw[i * 4..i * 4 + 4].try_into().unwrap()));
        let mut payload = Vec::new();
        if length != 0 {
            extend(&mut payload, &raw[26..])?;
        }
        Ok(Self { words, payload })
    }
    pub fn encode(&self) -> Result<Vec<u8>, Error> {
        if self.payload.len() > MAX_MESSAGE - 26 {
            return Err(Error::Size);
        }
        let length = if self.payload.is_empty() {
            0
        } else {
            self.payload.len() + 2
        };
        let mut raw = Vec::new();
        raw.try_reserve_exact(24 + length)
            .map_err(|_| Error::Allocation)?;
        for value in self.words {
            raw.extend(value.to_be_bytes());
        }
        raw.extend((length as u32).to_be_bytes());
        if length != 0 {
            raw.extend([0, 0]);
            raw.extend_from_slice(&self.payload);
        }
        Ok(raw)
    }
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Packet {
    pub direction: u32,
    pub message: Message,
}

#[derive(Default)]
pub struct ServiceFramer {
    buffer: Vec<u8>,
}
impl ServiceFramer {
    pub fn reset(&mut self) {
        self.buffer.clear();
    }
    pub fn buffered(&self) -> usize {
        self.buffer.len()
    }
    pub fn finish(&self) -> Result<(), Error> {
        if self.buffer.is_empty() {
            Ok(())
        } else {
            Err(Error::TruncatedService)
        }
    }
    pub fn feed(&mut self, mut input: &[u8]) -> Result<Vec<Message>, Error> {
        let mut messages = Vec::new();
        let result = (|| {
            while !input.is_empty() {
                // Read exactly the next needed header/body, avoiding repeated
                // shifting of a large batch of coalesced messages.
                let needed = if self.buffer.len() < 24 {
                    24
                } else {
                    let length =
                        u32::from_be_bytes(self.buffer[20..24].try_into().unwrap()) as usize;
                    if length > MAX_MESSAGE - 24 {
                        return Err(Error::Size);
                    }
                    24 + length
                };
                let count = input.len().min(needed - self.buffer.len());
                extend(&mut self.buffer, &input[..count])?;
                input = &input[count..];
                if self.buffer.len() >= 24 {
                    let length =
                        u32::from_be_bytes(self.buffer[20..24].try_into().unwrap()) as usize;
                    if length > MAX_MESSAGE - 24 {
                        return Err(Error::Size);
                    }
                    if self.buffer.len() == 24 + length {
                        let message = Message::decode(&self.buffer)?;
                        messages.try_reserve(1).map_err(|_| Error::Allocation)?;
                        messages.push(message);
                        self.buffer.clear();
                    }
                }
            }
            Ok(())
        })();
        if let Err(e) = result {
            self.reset();
            return Err(e);
        }
        Ok(messages)
    }
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Service,
    Total,
    ExcludesPrefix,
    Platform(u32),
}
/// Each instance owns its channel and partial bytes. Platform payloads are
/// dispatched incrementally, including complete gaze before an image finishes.
pub struct Framer {
    mode: Mode,
    inner: ServiceFramer,
    header: Vec<u8>,
    mask: u32,
    remaining: usize,
    body: Vec<u8>,
}
impl Framer {
    pub fn mode(&self) -> Mode {
        self.mode
    }

    pub fn new(mode: Mode) -> Result<Self, Error> {
        if matches!(mode,Mode::Platform(channel) if channel>=12) {
            return Err(Error::Channel);
        }
        Ok(Self {
            mode,
            inner: ServiceFramer::default(),
            header: Vec::new(),
            mask: 0,
            remaining: 0,
            body: Vec::new(),
        })
    }
    pub fn reset(&mut self) {
        self.inner.reset();
        self.header.clear();
        self.body.clear();
        self.mask = 0;
        self.remaining = 0;
    }
    pub fn buffered(&self) -> usize {
        self.inner.buffered() + self.header.len() + self.body.len()
    }
    pub fn finish(&self) -> Result<(), Error> {
        if !self.header.is_empty() || self.remaining != 0 {
            return Err(Error::TruncatedUsb);
        }
        self.inner.finish()
    }
    pub fn feed(&mut self, mut input: &[u8]) -> Result<Vec<Packet>, Error> {
        let mut packets = Vec::new();
        let result = (|| {
            if matches!(self.mode, Mode::Service) {
                for message in self.inner.feed(input)? {
                    packets.push(Packet {
                        direction: 0,
                        message,
                    });
                }
                return Ok(());
            }
            while !input.is_empty() {
                if self.remaining == 0 {
                    let count = (8 - self.header.len()).min(input.len());
                    extend(&mut self.header, &input[..count])?;
                    input = &input[count..];
                    if self.header.len() < 8 {
                        break;
                    }
                    self.mask = u32::from_le_bytes(self.header[..4].try_into().unwrap());
                    let length = u32::from_le_bytes(self.header[4..].try_into().unwrap()) as usize;
                    let total = length
                        .checked_add(if matches!(self.mode, Mode::ExcludesPrefix) {
                            8
                        } else {
                            0
                        })
                        .ok_or(Error::Size)?;
                    let min = if matches!(self.mode, Mode::Platform(_)) {
                        9
                    } else {
                        32
                    };
                    if !(min..=MAX_MESSAGE + 8).contains(&total) {
                        return Err(Error::Size);
                    }
                    self.header.clear();
                    self.remaining = total - 8;
                }
                let count = self.remaining.min(input.len());
                if let Mode::Platform(channel) = self.mode {
                    if self.mask & (1 << channel) != 0 {
                        for message in self.inner.feed(&input[..count])? {
                            packets.push(Packet {
                                direction: self.mask,
                                message,
                            });
                        }
                    }
                } else {
                    extend(&mut self.body, &input[..count])?;
                }
                self.remaining -= count;
                input = &input[count..];
                if self.remaining == 0 && !matches!(self.mode, Mode::Platform(_)) {
                    let message = Message::decode(&self.body)?;
                    packets.push(Packet {
                        direction: self.mask,
                        message,
                    });
                    self.body.clear();
                }
            }
            Ok(())
        })();
        if let Err(e) = result {
            self.reset();
            return Err(e);
        }
        Ok(packets)
    }
}
pub fn platform_writes(inner: &[u8], channel: u32) -> Result<Vec<Vec<u8>>, Error> {
    if channel >= 12 {
        return Err(Error::Channel);
    }
    Message::decode(inner)?;
    let mut result = Vec::new();
    let mut offset = 0;
    while offset < inner.len() {
        let mut count = (inner.len() - offset).min(0xff7);
        if count.is_multiple_of(512) {
            count -= 1;
        }
        let mut chunk = Vec::new();
        chunk.extend(channel.to_le_bytes());
        chunk.extend((count as u32).to_le_bytes());
        extend(&mut chunk, &inner[offset..offset + count])?;
        result.push(chunk);
        offset += count;
    }
    Ok(result)
}
pub fn wrap(inner: &[u8], direction: u32, excludes_prefix: bool) -> Result<Vec<u8>, Error> {
    Message::decode(inner)?;
    let mut raw = Vec::new();
    raw.extend(direction.to_le_bytes());
    raw.extend(((inner.len() + if excludes_prefix { 0 } else { 8 }) as u32).to_le_bytes());
    extend(&mut raw, inner)?;
    Ok(raw)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn message(payload: Vec<u8>) -> Vec<u8> {
        Message {
            words: [0x53, 0, 0, 0x505, 17],
            payload,
        }
        .encode()
        .unwrap()
    }
    fn envelope(mask: u32, body: &[u8]) -> Vec<u8> {
        let mut b = mask.to_le_bytes().to_vec();
        b.extend(((body.len() + 8) as u32).to_le_bytes());
        b.extend(body);
        b
    }
    #[test]
    fn incremental_channel_dispatch_and_error_recovery() {
        let a = message(b"gaze".to_vec());
        let b = message(vec![2; 40000]);
        let wire = [
            envelope(1, &a[..3]),
            envelope(2, b"unselected"),
            envelope(1, &a[3..]),
            envelope(3, &b),
        ]
        .concat();
        for size in [1, 7, 8, 24, 127, 16384, wire.len()] {
            let mut f = Framer::new(Mode::Platform(0)).unwrap();
            let mut messages = Vec::new();
            for part in wire.chunks(size) {
                messages.extend(f.feed(part).unwrap());
                assert!(f.buffered() <= MAX_MESSAGE + 8);
            }
            f.finish().unwrap();
            assert_eq!(messages.len(), 2);
            assert_eq!(messages[1].direction, 3);
            assert_eq!(messages[0].message.payload, b"gaze");
        }
        let mut f = Framer::new(Mode::Platform(0)).unwrap();
        let pair = envelope(1, &[a.clone(), b].concat());
        assert_eq!(f.feed(&pair[..8 + a.len()]).unwrap().len(), 1);
        assert_eq!(f.finish(), Err(Error::TruncatedUsb));
        f.reset();
        assert!(f.feed(&[1, 0, 0, 0, 8, 0, 0, 0]).is_err());
        assert_eq!(f.feed(&envelope(1, &a)).unwrap().len(), 1);
    }
    #[test]
    fn every_prefix_and_outer_profile() {
        let raw = message(vec![11; 513]);
        for mode in [Mode::Service, Mode::Total, Mode::ExcludesPrefix] {
            let wire = match mode {
                Mode::Service => raw.clone(),
                _ => wrap(&raw, 42, matches!(mode, Mode::ExcludesPrefix)).unwrap(),
            };
            for split in 1..wire.len() {
                let mut f = Framer::new(mode).unwrap();
                assert!(f.feed(&wire[..split]).unwrap().is_empty());
                assert!(f.finish().is_err());
                assert_eq!(f.feed(&wire[split..]).unwrap().len(), 1);
                f.finish().unwrap();
            }
        }
    }
    #[test]
    fn output_chunks_and_nonzero_payload_prefix() {
        for len in [0, 1, 486, 487, 488, 1000, 4087, 12000, MAX_MESSAGE - 26] {
            let raw = message(vec![0; len]);
            let chunks = platform_writes(&raw, 11).unwrap();
            let rebuilt = chunks
                .iter()
                .flat_map(|c| c[8..].iter().copied())
                .collect::<Vec<_>>();
            assert_eq!(rebuilt, raw);
            for c in chunks {
                assert!(c.len() - 8 <= 4087);
                assert_ne!((c.len() - 8) % 512, 0);
            }
        }
        let mut raw = message(vec![1]);
        raw[25] = 1;
        let mut f = ServiceFramer::default();
        assert_eq!(f.feed(&raw), Err(Error::Prefix));
        assert_eq!(f.feed(&message(Vec::new())).unwrap().len(), 1);
    }
}
