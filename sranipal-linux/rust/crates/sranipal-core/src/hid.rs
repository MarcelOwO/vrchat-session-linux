//! HTC status, challenge and predictor reports; bounded HID descriptor parsing.
//! No device operations. Unspecified status-request bytes are zero initialized.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(i32)]
pub enum Error {
    Bounds = 10,
    Report = 11,
    Serial = 12,
    Descriptor = 13,
}
pub type Result<T> = std::result::Result<T, Error>;
pub const REPORT_LENGTH: usize = 64;
pub const MAX_DESCRIPTOR: usize = 4096;
/// USB product string required by the original HTC headset selector. Sysfs
/// appends a single newline when it exposes the string as an attribute.
pub fn is_vive_pro_product(attribute: &[u8]) -> bool {
    matches!(attribute, b"VIVE Pro" | b"VIVE Pro\n")
}

pub fn status(report: &[u8]) -> Result<(u8, [u8; 2])> {
    if report.len() != 64 || report[..3] != [3, 0xd0, 0x2c] {
        return Err(Error::Report);
    }
    Ok((report[61], [report[62], report[63]]))
}
const fn crc_table() -> [u32; 256] {
    let mut out = [0; 256];
    let mut i = 0;
    while i < 256 {
        let mut n = i as u32;
        let mut b = 0;
        while b < 8 {
            n = (n >> 1) ^ if n & 1 != 0 { 0xedb88320 } else { 0 };
            b += 1;
        }
        out[i] = n;
        i += 1;
    }
    out
}
const CRC: [u32; 256] = crc_table();
pub fn challenge_crc(serial: &[u8], nonce: &[u8]) -> Result<u32> {
    if serial.is_empty() || serial.len() > 1024 || serial.contains(&0) {
        return Err(Error::Serial);
    }
    if nonce.len() != 2 {
        return Err(Error::Report);
    }
    let mut crc = u32::MAX;
    for b in serial.iter().chain(nonce) {
        crc = (crc >> 8) ^ CRC[((crc ^ u32::from(*b)) & 255) as usize];
    }
    Ok(!crc)
}
fn base() -> [u8; 64] {
    let mut out = [0; 64];
    out[..4].copy_from_slice(&[4, 0x78, 0x29, 0x38]);
    out
}
pub fn keepalive(serial: &[u8], report: &[u8]) -> Result<[u8; 64]> {
    let (_, nonce) = status(report)?;
    let crc = challenge_crc(serial, &nonce)?;
    let mut out = base();
    out[10] = 8;
    out[47] = ((crc >> 25) | 0x80) as u8;
    out[48] = (crc >> 17) as u8;
    out[49] = (crc >> 9) as u8;
    Ok(out)
}
pub fn status_request() -> [u8; 64] {
    let mut out = base();
    out[4] = 1;
    out[12] = 1;
    out
}
pub fn tracking_status(value: u8) -> [u8; 64] {
    let mut out = base();
    out[10] = 4;
    out[46] = if value == 0 { 0x10 } else { 0x11 };
    out
}
pub fn valid_feature(report: &[u8]) -> bool {
    report.len() == 64 && report[..4] == [4, 0x78, 0x29, 0x38]
}

#[derive(Clone, Copy, Default)]
struct Globals {
    page: Option<u32>,
    size: u32,
    id: u32,
    count: u32,
}
struct Field {
    application: Option<usize>,
    bits: u64,
    constant: bool,
}
struct Descriptor {
    usages: Vec<(u32, u32)>,
    fields: Vec<Field>,
}
fn parse(descriptor: &[u8], feature: bool) -> Result<Descriptor> {
    if descriptor.len() > MAX_DESCRIPTOR {
        return Err(Error::Bounds);
    }
    let mut g = Globals::default();
    let mut stack = Vec::new();
    let mut usages = Vec::new();
    let mut application = None;
    let mut depth = 0;
    let mut ambiguous = false;
    let mut pos = 0;
    let mut out = Descriptor {
        usages: Vec::new(),
        fields: Vec::new(),
    };
    while pos < descriptor.len() {
        let prefix = descriptor[pos];
        pos += 1;
        if prefix == 0xfe {
            if pos + 2 > descriptor.len() {
                return Err(Error::Descriptor);
            }
            let size = descriptor[pos] as usize;
            pos += 2;
            if pos + size > descriptor.len() || feature {
                return Err(Error::Descriptor);
            }
            pos += size;
            continue;
        }
        let size = [0, 1, 2, 4][(prefix & 3) as usize];
        if pos + size > descriptor.len() {
            return Err(Error::Descriptor);
        }
        let mut raw = [0; 4];
        raw[..size].copy_from_slice(&descriptor[pos..pos + size]);
        pos += size;
        let value = u32::from_le_bytes(raw);
        let kind = (prefix >> 2) & 3;
        let tag = prefix >> 4;
        match (kind, tag) {
            (1, 0) => g.page = Some(value),
            (1, 7) => g.size = value,
            (1, 8) => {
                if feature && !(1..=255).contains(&value) {
                    return Err(Error::Descriptor);
                }
                g.id = value;
            }
            (1, 9) => g.count = value,
            (1, 10) => stack.push(g),
            (1, 11) => g = stack.pop().ok_or(Error::Descriptor)?,
            (2, 0) => usages.push(if size == 4 {
                (Some(value >> 16), value & 65535)
            } else {
                (g.page, value)
            }),
            (2, 1 | 2 | 10) => ambiguous = true,
            (0, _) => {
                match tag {
                    10 => {
                        if depth == 0 && value == 1 {
                            let Some((Some(page), usage)) = usages.first().copied() else {
                                return Err(Error::Descriptor);
                            };
                            if ambiguous {
                                return Err(Error::Descriptor);
                            }
                            application = Some(out.usages.len());
                            out.usages.push((page, usage));
                        }
                        depth += 1;
                    }
                    12 => {
                        if depth == 0 {
                            return Err(Error::Descriptor);
                        }
                        depth -= 1;
                        if depth == 0 {
                            application = None;
                        }
                    }
                    11 if feature && g.id == 4 => {
                        if g.size == 0 || g.count == 0 {
                            return Err(Error::Descriptor);
                        }
                        out.fields.push(Field {
                            application,
                            bits: u64::from(g.size) * u64::from(g.count),
                            constant: value & 1 != 0,
                        });
                    }
                    _ => (),
                }
                usages.clear();
                ambiguous = false;
            }
            _ => (),
        }
    }
    if depth != 0 || !stack.is_empty() {
        return Err(Error::Descriptor);
    }
    Ok(out)
}
pub fn top_level_usages(descriptor: &[u8]) -> Result<Vec<(u32, u32)>> {
    Ok(parse(descriptor, false)?.usages)
}
pub fn has_tracking_status_report(descriptor: &[u8]) -> Result<bool> {
    let parsed = parse(descriptor, true)?;
    let Some(first) = parsed.fields.first() else {
        return Ok(false);
    };
    let Some(application) = first.application else {
        return Ok(false);
    };
    if parsed.usages[application] != (0xff00, 1)
        || parsed
            .fields
            .iter()
            .any(|f| f.application != Some(application))
    {
        return Ok(false);
    }
    if parsed
        .fields
        .iter()
        .try_fold(0u64, |sum, f| sum.checked_add(f.bits))
        != Some(504)
    {
        return Ok(false);
    }
    let report = tracking_status(1);
    let mut offset = 0usize;
    for field in parsed.fields {
        let end = offset + field.bits as usize;
        if field.constant && (offset..end).any(|bit| report[1 + bit / 8] & (1 << (bit % 8)) != 0) {
            return Ok(false);
        }
        offset = end;
    }
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn crc_and_packets() {
        assert_eq!(challenge_crc(b"1234567", b"89"), Ok(0xcbf43926));
        let mut report = [0; 64];
        report[..3].copy_from_slice(&[3, 0xd0, 0x2c]);
        report[61] = 17;
        report[62..].copy_from_slice(b"89");
        assert_eq!(status(&report), Ok((17, *b"89")));
        let out = keepalive(b"1234567", &report).unwrap();
        assert!(valid_feature(&out));
        assert_eq!(&out[47..50], &[0xe5, 0xfa, 0x1c]);
        assert_eq!(tracking_status(255), tracking_status(1));
        assert_ne!(tracking_status(0), tracking_status(1));
        assert_eq!(status_request()[4], 1);
        assert_eq!(status_request()[12], 1);
        assert!(challenge_crc(b"a\0", b"12").is_err());
        assert!(status(&report[..63]).is_err());
    }
    fn desc(fields: &[u8]) -> Vec<u8> {
        [&[6, 0, 255, 9, 1, 0xa1, 1][..], fields, &[0xc0]].concat()
    }
    #[test]
    fn collection_feature_and_constant_ownership() {
        let data = [0x85, 4, 0x75, 8, 0x95, 63, 0xb1, 2];
        assert_eq!(top_level_usages(&desc(&data)), Ok(vec![(0xff00, 1)]));
        assert_eq!(has_tracking_status_report(&desc(&data)), Ok(true));
        assert_eq!(
            has_tracking_status_report(&desc(&[0x85, 4, 0x75, 8, 0x95, 63, 0xb1, 3])),
            Ok(false)
        );
        assert_eq!(
            has_tracking_status_report(&desc(&[
                0x85, 4, 0x75, 8, 0x95, 62, 0xb1, 2, 0x95, 1, 0xb1, 1
            ])),
            Ok(true)
        );
        let mut two = desc(&data);
        two.extend(desc(&data));
        assert_eq!(has_tracking_status_report(&two), Ok(false));
    }
    #[test]
    fn descriptor_bounds_stacks_long_items_and_overflow() {
        for bad in [&[0xfe][..], &[0xb4], &[0xc0], &[0xa1, 1], &[0x06, 0]] {
            assert!(top_level_usages(bad).is_err());
        }
        assert_eq!(top_level_usages(&[0xfe, 1, 1, 0]), Ok(vec![]));
        assert!(has_tracking_status_report(&[0xfe, 1, 1, 0]).is_err());
        let mut fields = vec![0x85, 4, 0x77, 255, 255, 255, 255, 0x97, 255, 255, 255, 255];
        fields.extend([0xb1, 2, 0xb1, 2]);
        assert_eq!(has_tracking_status_report(&desc(&fields)), Ok(false));
        assert!(top_level_usages(&vec![0; 4097]).is_err());
    }
}
