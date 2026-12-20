use super::*;

fn frequency_pair(r: &mut Reader<'_>) -> Result<(u32, u32)> {
    r.expect(0x22af8)?;
    Ok((r.uint()?, r.uint()?))
}

fn frequency_pair_count(r: &mut Reader<'_>) -> Result<usize> {
    let desc = r.descriptor()?;
    let count = ((desc >> 16) & 0xfff)
        .checked_sub(1)
        .ok_or(Error::Descriptor)? as usize;
    if desc & 0xffff != 0x100 || r.rest.len() != 9 + 27 * count {
        return Err(Error::Descriptor);
    }
    r.uint()?;
    Ok(count)
}

/// Parse the advertised (mode, Hz) pairs of a successful 1670 response.
/// Keep wire order, including duplicate rates and mode zero.
pub fn advanced_frequency_pairs(data: &[u8]) -> Result<Vec<(u32, u32)>> {
    let mut r = Reader::new(data)?;
    let count = frequency_pair_count(&mut r)?;
    (0..count).map(|_| frequency_pair(&mut r)).collect()
}

fn text_fields(r: &mut Reader<'_>) -> Result<Vec<u8>> {
    let mut out = vec![0; 4];
    let mut count = 0u32;
    while !r.rest.is_empty() {
        if count >= (0x2ee0 - 0x488 - 0x208) / 124 - 1 {
            return Err(Error::Bounds);
        }
        r.expect(0x22710)?;
        let id = r.uint()?;
        let value = cstring(r.blob(20, MAX_PAYLOAD)?, 119);
        out.extend(id.to_le_bytes());
        text(&mut out, value);
        count += 1;
    }
    out[..4].copy_from_slice(&count.to_le_bytes());
    Ok(out)
}
fn catalog(r: &mut Reader<'_>, columns: bool) -> Result<Vec<u8>> {
    let desc = r.descriptor()?;
    let count = ((desc >> 16) & 0xfff)
        .checked_sub(1)
        .ok_or(Error::Descriptor)?;
    let width = if columns { 0x8c } else { 0x88 };
    if desc & 0xffff != 0x100 || count > (0x2ee0 - 0x488 - 0x208) / width {
        return Err(Error::Bounds);
    }
    r.uint()?;
    let mut out = count.to_le_bytes().to_vec();
    for _ in 0..count {
        r.expect(if columns { 0x51388 } else { 0x41389 })?;
        let id = r.uint()?;
        let first = cstring(r.blob(20, MAX_PAYLOAD)?, 63);
        let second = cstring(r.blob(20, MAX_PAYLOAD)?, 63);
        let value = r.uint()?;
        let extra = if columns {
            r.uint()?
        } else {
            platform_stream(id)
        };
        out.extend(id.to_le_bytes());
        out.extend(value.to_le_bytes());
        out.extend(extra.to_le_bytes());
        text(&mut out, first);
        text(&mut out, second);
    }
    Ok(out)
}

/// Successful response/notification bodies only. Status correlation and whether
/// a response may advance device state remain the caller's responsibility.
/// option: unit-information 1 revision / 2 platform-service, ignored otherwise.
pub fn decode_reply(opcode: u32, option: u32, data: &[u8]) -> Result<Vec<u8>> {
    let mut r = Reader::new(data)?;
    let mut out = Vec::new();
    match opcode {
        1010 | 1020 | 1030 | 1031 | 1060 | 1070 | 1080 | 1081 | 1110 | 1470 => {}
        1000 | 1032 | 1071 | 3220 | 3180 | 3190 => {
            out.extend(r.uint()?.to_le_bytes());
        }
        1100 => {
            out.extend(r.blob(0x15, MAX_BLOB)?);
        }
        1600 => {
            for _ in 0..3 {
                out.extend(r.uint()?.to_le_bytes());
            }
        }
        3170 => {
            let v = r.uint()?;
            out.extend(if v == 1 || v == 2 { v } else { 3 }.to_le_bytes());
        }
        1610 | 1640 => {
            out.extend(r.fixed()?.to_le_bytes());
        }
        1650 | 1680 => {
            let (mode, hz) = frequency_pair(&mut r)?;
            if opcode == 1680 {
                out.extend((hz as f32).to_le_bytes());
            } else {
                out.extend(mode.to_le_bytes());
                out.extend(hz.to_le_bytes());
            }
        }
        1630 => {
            if data.len() > 65536 {
                return Err(Error::Bounds);
            }
            let tag = r.take(1)?[0];
            let size = r.be()?;
            let count = r.be()? as usize;
            if tag != 0x18 || size as u64 != 4 + count as u64 * 4 || r.rest.len() != count * 4 {
                return Err(Error::Type);
            }
            out.extend((count.min(10) as u32).to_le_bytes());
            for i in 0..count {
                let v = (r.be()? as i32 as f32) * (1.0 / 65536.0);
                if i < 10 {
                    out.extend(v.to_le_bytes());
                }
            }
        }
        1670 => {
            let count = frequency_pair_count(&mut r)?;
            out.extend((count as u32).to_le_bytes());
            for _ in 0..count {
                let (mode, hz) = frequency_pair(&mut r)?;
                out.extend(mode.to_le_bytes());
                out.extend(hz.to_le_bytes());
            }
        }
        1200 | 1210 => {
            out = catalog(&mut r, opcode == 1210)?;
        }
        1330 | 1490 => {
            out = text_fields(&mut r)?;
        }
        1420 => {
            if ![1, 2].contains(&option) {
                return Err(Error::Unsupported);
            }
            for cap in [128, 64, 64, 128] {
                let raw = r.blob(20, 4096)?;
                let value = if option == 2 {
                    cstring(raw, cap - 1)
                } else {
                    raw
                };
                if !value.is_ascii() {
                    return Err(Error::Ascii);
                }
                text(&mut out, value);
            }
        }
        _ => return Err(Error::Unsupported),
    }
    r.finish()?;
    Ok(out)
}

pub fn parse_tracker_uint32(bytes: &[u8]) -> Result<u32> {
    if bytes.len() > 119 || !bytes.is_ascii() || bytes.contains(&0) {
        return Err(Error::Ascii);
    }
    let mut text = bytes;
    while text.first().is_some_and(|c| b" \t\n\r\x0b\x0c".contains(c)) {
        text = &text[1..];
    }
    let negative = text.first() == Some(&b'-');
    if text.first().is_some_and(|v| *v == b'+' || *v == b'-') {
        text = &text[1..];
    }
    let base = if text.starts_with(b"0x") || text.starts_with(b"0X") {
        text = &text[2..];
        16
    } else if text.first() == Some(&b'0') {
        8
    } else {
        10
    };
    let mut value = 0u64;
    let mut overflow = false;
    for &c in text {
        let digit = match c {
            b'0'..=b'9' => (c - b'0') as u64,
            b'a'..=b'f' => (c - b'a' + 10) as u64,
            b'A'..=b'F' => (c - b'A' + 10) as u64,
            _ => break,
        };
        if digit >= base {
            break;
        }
        if !overflow {
            value = value * base + digit;
            if value > u32::MAX as u64 {
                overflow = true;
            }
        }
    }
    if overflow {
        Ok(u32::MAX)
    } else if negative {
        Ok((value as u32).wrapping_neg())
    } else {
        Ok(value as u32)
    }
}

/// Canonical text-field list -> source 40/48-byte value/presence slots.
pub fn tracker_record(fields: &[u8], initial: &[u8]) -> Result<Vec<u8>> {
    if initial.len() != 40 && initial.len() != 48 {
        return Err(Error::Record);
    }
    let mut r = Reader::new(fields)?;
    let count = r.le()?;
    let mut out = initial.to_vec();
    for _ in 0..count {
        let id = r.le()?;
        let size = r.le()? as usize;
        let value = r.take(size)?;
        let offset = match id {
            0 => 8,
            1 => 0,
            2 => 24,
            3 => 16,
            8 => 32,
            7 if out.len() == 48 => 40,
            _ => continue,
        };
        let word = if id == 7 {
            parse_tracker_uint32(value)?
        } else {
            match value {
                b"true" => 1,
                b"false" => 0,
                _ => return Err(Error::Boolean),
            }
        };
        out[offset..offset + 4].copy_from_slice(&word.to_le_bytes());
        out[offset + 4..offset + 8].copy_from_slice(&1u32.to_le_bytes());
    }
    r.finish()?;
    Ok(out)
}
