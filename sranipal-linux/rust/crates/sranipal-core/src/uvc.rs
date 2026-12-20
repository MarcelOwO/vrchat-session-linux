//! Facial camera descriptors, reports and recovered property retry loops.
//! Pure data/transport-injected algorithms; no device access or Windows code.
pub const GUID: [u8; 16] = [
    0xda, 0x0b, 0xcb, 0x2c, 0x31, 0x63, 0xdb, 0x4f, 0x85, 0x0e, 0x79, 0x05, 0x4d, 0xbd, 0x56, 0x71,
];
pub const SETTINGS: [(u8, u8); 11] = [
    (0, 0x40),
    (8, 1),
    (0x70, 0),
    (2, 0xff),
    (3, 0xff),
    (4, 0xff),
    (0x0e, 0xff),
    (5, 0xb2),
    (6, 0xb2),
    (7, 0xb2),
    (0x0f, 3),
];
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(i32)]
pub enum Error {
    Bounds = 10,
    Descriptor = 11,
    Selection = 12,
    Report = 13,
}
pub type Result<T> = std::result::Result<T, Error>;
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Extension {
    pub configuration: u8,
    pub interface: u8,
    pub alternate: u8,
    pub unit: u8,
    pub guid: [u8; 16],
    pub controls: Vec<u8>,
}
impl Extension {
    pub fn supports(&self, selector: usize) -> bool {
        selector > 0
            && selector <= self.controls.len() * 8
            && self.controls[(selector - 1) / 8] & (1 << ((selector - 1) % 8)) != 0
    }
}
pub fn extensions(raw: &[u8]) -> Result<Vec<Extension>> {
    if raw.len() > 1024 * 1024 {
        return Err(Error::Bounds);
    }
    let mut at = 0;
    let mut configuration = None;
    let mut interface = None;
    let mut end = None;
    let mut found = Vec::new();
    while at < raw.len() {
        if end == Some(at) {
            configuration = None;
            interface = None;
            end = None;
        }
        if raw.len() - at < 2 {
            return Err(Error::Descriptor);
        }
        let n = raw[at] as usize;
        let kind = raw[at + 1];
        if n < 2 || at + n > raw.len() || end.is_some_and(|end| at + n > end) {
            return Err(Error::Descriptor);
        }
        let start = at;
        let d = &raw[at..at + n];
        at += n;
        match kind {
            2 => {
                if n < 9 || end.is_some() {
                    return Err(Error::Descriptor);
                }
                let total = u16::from_le_bytes([d[2], d[3]]) as usize;
                if total < n || start + total > raw.len() {
                    return Err(Error::Descriptor);
                }
                end = Some(start + total);
                configuration = Some(d[5]);
                interface = None;
            }
            4 => {
                if n < 9 {
                    return Err(Error::Descriptor);
                }
                interface = Some((d[2], d[3], d[5], d[6]));
            }
            0x24 if interface.is_some_and(|(_, _, class, sub)| class == 14 && sub == 1)
                && n >= 3
                && d[2] == 6 =>
            {
                let Some(configuration) = configuration else {
                    return Err(Error::Descriptor);
                };
                if n < 24 {
                    return Err(Error::Descriptor);
                }
                let position = 22 + d[21] as usize;
                if position >= n {
                    return Err(Error::Descriptor);
                }
                let size = d[position] as usize;
                if n != 24 + d[21] as usize + size || d[3] == 0 || size == 0 {
                    return Err(Error::Descriptor);
                }
                let (iface, alt, _, _) = interface.unwrap();
                found.push(Extension {
                    configuration,
                    interface: iface,
                    alternate: alt,
                    unit: d[3],
                    guid: d[4..20].try_into().unwrap(),
                    controls: d[position + 1..position + 1 + size].to_vec(),
                });
            }
            _ => {}
        }
    }
    Ok(found)
}
pub fn select(units: &[Extension], configuration: u8, interface: Option<u8>) -> Result<Extension> {
    let mut found = units.iter().filter(|u| {
        u.configuration == configuration
            && u.alternate == 0
            && interface.is_none_or(|i| i == u.interface)
            && u.guid == GUID
            && u.supports(2)
    });
    let unit = found.next().ok_or(Error::Selection)?;
    if found.next().is_some() {
        return Err(Error::Selection);
    }
    Ok(unit.clone())
}
fn buffer(length: usize) -> Result<Vec<u8>> {
    if !(17..=65536).contains(&length) {
        return Err(Error::Bounds);
    }
    Ok(vec![0; length])
}
pub fn register_report(length: usize, address: u8, value: u8) -> Result<Vec<u8>> {
    let mut r = buffer(length)?;
    r[..5].copy_from_slice(&[0x50, 0xab, 0x60, 1, 1]);
    r[8..13].copy_from_slice(&[address, 0x90, 1, 0, 1]);
    r[16] = value;
    Ok(r)
}
pub fn mode_report(length: usize) -> Result<Vec<u8>> {
    let mut r = buffer(length)?;
    r[..13].copy_from_slice(&[
        0x51, 0xa2, 0x60, 4, 1, 0x80, 0x18, 0x11, 0x14, 0x90, 1, 0, 1,
    ]);
    Ok(r)
}
pub fn stream_report(length: usize, enabled: bool) -> Result<Vec<u8>> {
    let mut r = buffer(length)?;
    r[..4].copy_from_slice(&[0x50, 0x14, 0, u8::from(enabled)]);
    Ok(r)
}
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Exchange {
    pub status: i32,
    pub write_status: i32,
    pub buffer: Vec<u8>,
    pub writes: u32,
    pub reads: u32,
    pub last_marker: u8,
}
impl Exchange {
    pub fn validated_mode(&self) -> Option<bool> {
        if self.buffer.len() >= 18
            && self.status == 0
            && self.write_status == 0
            && self.last_marker == 0x56
        {
            Some(self.buffer[16] != 0)
        } else {
            None
        }
    }
}
pub trait PropertyIo {
    type Failure: From<Error>;
    /// Report is updated in place even when the signed helper status is nonzero.
    /// Native syscall failures are separate Err values, never retried here.
    fn call(&mut self, write: bool, report: &mut [u8]) -> std::result::Result<i32, Self::Failure>;
    fn wait_ms(&mut self) -> std::result::Result<(), Self::Failure>;
}
fn helper<I: PropertyIo>(
    io: &mut I,
    write: bool,
    report: &mut [u8],
    lower_retry: bool,
) -> std::result::Result<i32, I::Failure> {
    let limit = if lower_retry { 12 } else { 1 };
    for attempt in 0..limit {
        let status = io.call(write, report)?;
        if status == 0 || attempt == limit - 1 {
            return Ok(status);
        }
        io.wait_ms()?;
    }
    unreachable!()
}
pub fn exchange<I: PropertyIo>(
    request: &[u8],
    io: &mut I,
    lower_retry: bool,
) -> std::result::Result<Exchange, I::Failure> {
    if !(2..=65536).contains(&request.len()) {
        return Err(Error::Bounds.into());
    }
    let mut request = request.to_vec();
    let mut writes = 1;
    let mut status = helper(io, true, &mut request, lower_retry)?;
    while status != 0 && writes < 12 {
        io.wait_ms()?;
        status = helper(io, true, &mut request, lower_retry)?;
        writes += 1;
    }
    let write_status = status;
    let mut result = request.clone();
    let mut reads = 0;
    let mut last_marker = 0;
    for outer in 0..12 {
        let mut incoming = vec![0; request.len()];
        for attempt in 0..12 {
            status = helper(io, false, &mut incoming, lower_retry)?;
            reads += 1;
            last_marker = incoming[0];
            if status == 0 && last_marker == 0x56 {
                break;
            }
            if attempt < 11 {
                io.wait_ms()?;
            }
        }
        result[..request.len() - 1].copy_from_slice(&incoming[1..]);
        if status == 0 || outer == 11 {
            break;
        }
        io.wait_ms()?;
    }
    Ok(Exchange {
        status,
        write_status,
        buffer: result,
        writes,
        reads,
        last_marker,
    })
}

#[cfg(test)]
mod tests;
