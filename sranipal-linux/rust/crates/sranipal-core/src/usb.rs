//! USB startup records and state transitions. No kernel or device operations.
pub const INFO_KEYS: [&str; 4] = [
    "/fw/upgradeprotocolversion",
    "/hw/platformtype",
    "/fw/t2serverversion",
    "/fw/fwversion",
];
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(i32)]
pub enum Error {
    Format = 10,
    Ascii = 11,
    Property = 12,
    Platform = 13,
    Firmware = 14,
    Server = 15,
    State = 16,
    Channel = 17,
    Exhausted = 18,
    Descriptor = 19,
    Topology = 20,
}
pub type Result<T> = std::result::Result<T, Error>;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Profile {
    Revision,
    Platform,
}

/// Preserve encounter order and the profiles' deliberately different line rules.
pub fn device_info(data: &[u8], profile: Profile) -> Result<Vec<(String, String)>> {
    if !(24..=512).contains(&data.len()) {
        return Err(Error::Format);
    }
    let length = u32::from_le_bytes(data[20..24].try_into().unwrap()) as usize;
    let payload = data
        .get(24..24usize.checked_add(length).ok_or(Error::Format)?)
        .ok_or(Error::Format)?;
    let mut properties = Vec::<(String, String)>::new();
    let mut add = |key: &[u8], value: &[u8]| -> Result<()> {
        if key.is_empty() || value.is_empty() || properties.iter().any(|(k, _)| k.as_bytes() == key)
        {
            return Err(Error::Property);
        }
        if !key.is_ascii() || !value.is_ascii() {
            return Err(Error::Ascii);
        }
        properties.push((
            String::from_utf8(key.to_vec()).unwrap(),
            String::from_utf8(value.to_vec()).unwrap(),
        ));
        Ok(())
    };
    match profile {
        Profile::Platform => {
            for raw in payload.split(|b| *b == b'\n') {
                let line = raw.strip_suffix(b"\r").unwrap_or(raw);
                let Some(eq) = line.iter().position(|b| *b == b'=') else {
                    continue;
                };
                let (key, value) = (&line[..eq], &line[eq + 1..]);
                if !INFO_KEYS.iter().any(|s| s.as_bytes() == key) {
                    continue;
                }
                if value.contains(&0) {
                    return Err(Error::Property);
                }
                add(key, value)?;
            }
        }
        Profile::Revision => {
            if !payload.is_ascii() {
                return Err(Error::Ascii);
            }
            // Python str.splitlines on ASCII splits these seven separators;
            // consecutive CR/LF creates an ignored empty line, equivalent to CRLF.
            for line in
                payload.split(|b| matches!(*b, b'\n' | b'\r' | 0x0b | 0x0c | 0x1c | 0x1d | 0x1e))
            {
                if line.is_empty() {
                    continue;
                }
                let eq = line
                    .iter()
                    .position(|b| *b == b'=')
                    .ok_or(Error::Property)?;
                if line[eq + 1..].contains(&b'=') {
                    return Err(Error::Property);
                }
                add(&line[..eq], &line[eq + 1..])?;
            }
        }
    }
    let value = |name: &str| {
        properties
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    };
    if value("/hw/platformtype") != Some("VR4U2P2") {
        return Err(Error::Platform);
    }
    if value("/fw/fwversion") != Some("2.41.0-942e3e4") {
        return Err(Error::Firmware);
    }
    if profile == Profile::Revision && value("/fw/t2serverversion") != Some("3.4.0-ee6bcb43") {
        return Err(Error::Server);
    }
    Ok(properties)
}

pub fn info_request() -> [u8; 24] {
    let mut out = [0; 24];
    out[0] = 1;
    out[8] = 1;
    out[12] = 4;
    out
}
/// kind 1 metadata OUT, 2 metadata IN, 3 channel open, 4 channel close.
pub fn setup(kind: u32, channel: u32) -> Result<[u8; 8]> {
    let (direction, request, value, length) = match kind {
        1 => (0x41, 0x30, 0, 24u16),
        2 => (0xc1, 0x30, 0, 512),
        3 | 4 if channel < 12 => (0x41, if kind == 3 { 0x41 } else { 0x42 }, channel as u8, 0),
        3 | 4 => return Err(Error::Channel),
        _ => return Err(Error::Format),
    };
    Ok([
        direction,
        request,
        value,
        0,
        0,
        0,
        length as u8,
        (length >> 8) as u8,
    ])
}
pub fn descriptor(data: &[u8]) -> Result<()> {
    if data.len() != 18 || data[..2] != [18, 1] {
        return Err(Error::Descriptor);
    }
    if data[8..12] != [4, 0x21, 0x0f, 2] {
        return Err(Error::Descriptor);
    }
    Ok(())
}
/// Linux USBDEVFS_CONNINFO_EX = IIIIB7s, x86-64 native little endian.
pub fn topology(data: &[u8]) -> Result<String> {
    if data.len() != 24 {
        return Err(Error::Topology);
    }
    let size = u32::from_le_bytes(data[..4].try_into().unwrap());
    let bus = u32::from_le_bytes(data[4..8].try_into().unwrap());
    let depth = data[16] as usize;
    if bus == 0
        || !(1..=7).contains(&depth)
        || size < 17 + depth as u32
        || data[17..17 + depth].contains(&0)
    {
        return Err(Error::Topology);
    }
    Ok(format!(
        "{}-{}",
        bus,
        data[17..17 + depth]
            .iter()
            .map(u8::to_string)
            .collect::<Vec<_>>()
            .join(".")
    ))
}

#[derive(Default, Debug)]
pub struct Startup {
    query: u32,
    probe: u32,
    channels: [u32; 12],
}
impl Startup {
    pub fn snapshot(&self) -> [u32; 4] {
        let mut open = 0;
        let mut busy = 0;
        for (i, state) in self.channels.iter().enumerate() {
            if *state == 1 {
                open |= 1 << i;
            }
            if *state != 0 {
                busy |= 1 << i;
            }
        }
        [self.query, self.probe, open, busy]
    }
    fn idle(&self) -> bool {
        self.channels.iter().all(|v| *v == 0)
    }
    pub fn query_check(&self) -> Result<()> {
        if self.query == 0 && self.idle() {
            Ok(())
        } else {
            Err(Error::State)
        }
    }
    pub fn query_begin(&mut self) -> Result<()> {
        self.query_check()?;
        self.query = 1;
        Ok(())
    }
    pub fn query_complete(&mut self) -> Result<()> {
        if self.query != 1 {
            return Err(Error::State);
        }
        self.query = 2;
        Ok(())
    }
    pub fn probe_begin(&mut self) -> Result<()> {
        if self.probe != 0 || !self.idle() {
            return Err(Error::State);
        }
        self.probe = 1;
        Ok(())
    }
    pub fn probe_complete(&mut self, method: u32) -> Result<()> {
        if ![2, 3].contains(&method) {
            return Err(Error::Format);
        }
        if self.probe != 1 {
            return Err(Error::State);
        }
        self.probe = method;
        Ok(())
    }
    pub fn channel_check(&self, channel: u32, opening: bool) -> Result<()> {
        let state = self.channels.get(channel as usize).ok_or(Error::Channel)?;
        if *state != u32::from(!opening) {
            return Err(Error::State);
        }
        Ok(())
    }
    pub fn channel_begin(&mut self, channel: u32, opening: bool) -> Result<()> {
        self.channel_check(channel, opening)?;
        self.channels[channel as usize] = if opening { 2 } else { 3 };
        Ok(())
    }
    pub fn channel_complete(&mut self, channel: u32, opening: bool) -> Result<()> {
        let state = self
            .channels
            .get_mut(channel as usize)
            .ok_or(Error::Channel)?;
        if *state != if opening { 2 } else { 3 } {
            return Err(Error::State);
        }
        *state = u32::from(opening);
        Ok(())
    }
    pub fn next_unused(&self) -> Result<u32> {
        self.channels
            .iter()
            .position(|v| *v == 0)
            .map(|i| i as u32)
            .ok_or(Error::Exhausted)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const GOOD:&[u8]=b"/hw/platformtype=VR4U2P2\n/fw/fwversion=2.41.0-942e3e4\n/fw/t2serverversion=3.4.0-ee6bcb43\n";
    fn response(data: &[u8]) -> Vec<u8> {
        let mut b = vec![0; 20];
        b.extend((data.len() as u32).to_le_bytes());
        b.extend(data);
        b
    }
    #[test]
    fn metadata_profiles_and_bounds() {
        assert_eq!(
            device_info(&response(GOOD), Profile::Platform)
                .unwrap()
                .len(),
            3
        );
        let mut data = GOOD.to_vec();
        data.extend(b"junk\n/vendor/other=\xff\n/fw/upgradeprotocolversion=type=1\r\n");
        assert_eq!(
            device_info(&response(&data), Profile::Platform)
                .unwrap()
                .len(),
            4
        );
        assert_eq!(
            device_info(&response(&data), Profile::Revision),
            Err(Error::Ascii)
        );
        assert_eq!(
            device_info(&response(GOOD)[..30], Profile::Platform),
            Err(Error::Format)
        );
        let mut bad = GOOD.to_vec();
        bad.extend(b"/hw/platformtype=VR4U2P2\n");
        assert_eq!(
            device_info(&response(&bad), Profile::Platform),
            Err(Error::Property)
        );
    }
    #[test]
    fn revision_splitlines_and_platform_server_policy() {
        for sep in [b'\n', b'\r', 11, 12, 28, 29, 30] {
            let data = GOOD
                .iter()
                .map(|b| if *b == b'\n' { sep } else { *b })
                .collect::<Vec<_>>();
            assert_eq!(
                device_info(&response(&data), Profile::Revision)
                    .unwrap()
                    .len(),
                3
            );
        }
        let data = b"/hw/platformtype=VR4U2P2\n/fw/fwversion=2.41.0-942e3e4\n";
        assert!(device_info(&response(data), Profile::Platform).is_ok());
        assert_eq!(
            device_info(&response(data), Profile::Revision),
            Err(Error::Server)
        );
    }
    #[test]
    fn uncertain_request_and_channel_are_never_unused() {
        let mut s = Startup::default();
        s.query_begin().unwrap();
        assert_eq!(s.query_begin(), Err(Error::State));
        s.query_complete().unwrap();
        assert_eq!(s.query_begin(), Err(Error::State));
        s.probe_begin().unwrap();
        assert_eq!(s.probe_begin(), Err(Error::State));
        s.probe_complete(3).unwrap();
        s.channel_begin(0, true).unwrap();
        assert_eq!(s.next_unused(), Ok(1));
        assert_eq!(s.channel_begin(0, true), Err(Error::State));
        assert_eq!(s.channel_complete(0, false), Err(Error::State));
        s.channel_complete(0, true).unwrap();
        s.channel_begin(0, false).unwrap();
        assert_eq!(s.next_unused(), Ok(1));
        s.channel_complete(0, false).unwrap();
        assert_eq!(s.next_unused(), Ok(0));
        for i in 0..12 {
            s.channel_begin(i, true).unwrap();
        }
        assert_eq!(s.next_unused(), Err(Error::Exhausted));
    }
    #[test]
    fn identity_topology_and_exact_query() {
        let mut d = [0; 18];
        d[..2].copy_from_slice(&[18, 1]);
        d[8..12].copy_from_slice(&[4, 0x21, 0x0f, 2]);
        descriptor(&d).unwrap();
        d[8] = 0;
        assert_eq!(descriptor(&d), Err(Error::Descriptor));
        let mut c = [0; 24];
        c[0] = 24;
        c[4] = 2;
        c[16] = 2;
        c[17] = 3;
        c[18] = 4;
        assert_eq!(topology(&c), Ok("2-3.4".into()));
        c[18] = 0;
        assert_eq!(topology(&c), Err(Error::Topology));
        assert_eq!(setup(2, 0).unwrap(), [0xc1, 0x30, 0, 0, 0, 0, 0, 2]);
        assert_eq!(info_request()[12], 4);
    }
}
