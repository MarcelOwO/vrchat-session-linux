use super::*;
use hmac::{Hmac, Mac};
use md5::Md5;

fn coordinate(out: &mut Vec<u8>, value: f32) -> Result<()> {
    if !value.is_finite() || !(-2097152.0..2097152.0).contains(&value) {
        return Err(Error::Coordinate);
    }
    let raw = (f64::from(value) * 4398046511104.0).trunc() as i64;
    typed(out, 4, &raw.to_be_bytes());
    Ok(())
}
fn stream(value: u32) -> Result<()> {
    if ![0x505, 0x508, 0x509, 0x50b].contains(&value) {
        Err(Error::Selection)
    } else {
        Ok(())
    }
}
/// Build only supported request bodies from canonical arguments. This is not a
/// passthrough for arbitrary opcodes or already serialized vendor commands.
pub fn command_payload(opcode: u32, args: &[u8]) -> Result<Vec<u8>> {
    let mut r = Reader::new(args)?;
    let mut out = Vec::new();
    match opcode {
        1010 | 1020 | 1060 | 1070 | 1071 | 1100 | 1200 | 1330 | 1420 | 1490 | 1600 | 1610
        | 1630 | 1650 | 1670 | 3170 => {}
        1000 => {
            vector(&mut out, &(0x10000..=0x10008).collect::<Vec<_>>());
        }
        1210 => {
            let v = r.le()?;
            if matches!(platform_stream(v), 0 | 17) {
                return Err(Error::Selection);
            }
            uint(&mut out, v);
        }
        1230 => {
            let v = r.le()?;
            stream(v)?;
            uint(&mut out, v);
        }
        1915 => {
            uint(&mut out, r.le()?);
        }
        1900 => {
            uint(&mut out, r.le()?);
            vector(&mut out, &[0]);
        }
        3160 => {
            let v = r.le()?;
            if !(1..=3).contains(&v) {
                return Err(Error::Selection);
            }
            uint(&mut out, v);
        }
        1660 => {
            descriptor(&mut out, 0x22af8);
            uint(&mut out, r.le()?);
            uint(&mut out, r.le()?);
        }
        1620 => {
            let v = r.float()?;
            if !v.is_finite() || v <= 0.0 || v >= 32768.0 {
                return Err(Error::Frequency);
            }
            let raw = (f64::from(v) * 65536.0).trunc() as i32;
            if raw == 0 {
                return Err(Error::Frequency);
            }
            typed(&mut out, 3, &raw.to_be_bytes());
        }
        1220 => {
            let id = r.le()?;
            stream(id)?;
            let count = r.le()?;
            if count > 256 {
                return Err(Error::Selection);
            }
            let mut fields = Vec::new();
            for _ in 0..count {
                let v = r.le()?;
                if fields.contains(&v) {
                    return Err(Error::Selection);
                }
                fields.push(v);
            }
            uint(&mut out, id);
            vector(&mut out, &fields);
        }
        1030 | 1031 | 1032 | 1080 | 1081 => {
            let count = if opcode == 1031 || opcode == 1081 {
                3
            } else {
                2
            };
            for _ in 0..count {
                coordinate(&mut out, r.float()?)?;
            }
            let eyes = r.le()?;
            if !(1..=3).contains(&eyes) {
                return Err(Error::Selection);
            }
            uint(&mut out, eyes);
        }
        1470 => {
            for _ in 0..2 {
                descriptor(&mut out, 0x31f41);
                for _ in 0..3 {
                    coordinate(&mut out, r.float()?)?;
                }
            }
        }
        1110 => {
            if args.is_empty() || args.len() > MAX_BLOB {
                return Err(Error::Bounds);
            }
            blob(&mut out, args);
            r.rest = &[];
        }
        _ => return Err(Error::Unsupported),
    }
    r.finish()?;
    Ok(out)
}

/// profile 1 PPU, 2 camera/platform, 3 camera/ReVision. Returned bodies echo
/// source fields except the explicit revision profile's fixed feature/slot.
pub fn authorize(profile: u32, reply: &[u8]) -> Result<Vec<u8>> {
    let mut r = Reader::new(reply)?;
    let mut feature = r.uint()?;
    let mut slot = r.uint()?;
    let challenge = r.blob(0x15, MAX_PAYLOAD)?;
    r.finish()?;
    if ![1, 2, 3].contains(&profile) {
        return Err(Error::Unsupported);
    }
    if profile != 1 && (challenge.len() > 4096 || (profile == 3 && challenge.is_empty())) {
        return Err(Error::Challenge);
    }
    if profile == 3 {
        feature = 1001;
        slot = 0;
    }
    let camera_key = &[
        112, 240, 94, 207, 10, 40, 102, 12, 173, 90, 105, 133, 170, 159, 133, 130,
    ];
    let key = if profile == 1 {
        b"aaaaaaaabbbbbbbbccccccccdddddddd".as_slice()
    } else {
        camera_key
    };
    let mut mac = Hmac::<Md5>::new_from_slice(key).map_err(|_| Error::Challenge)?;
    mac.update(challenge);
    let digest = mac.finalize().into_bytes();
    let mut out = Vec::new();
    uint(&mut out, feature);
    uint(&mut out, slot);
    blob(&mut out, &digest);
    if profile != 1 {
        blob(
            &mut out,
            &[
                0x99, 0x30, 0xc7, 0x98, 0x19, 0x93, 0xda, 0x87, 0x3a, 0xde, 0x2b, 0x0a, 0x62, 0x19,
                0xeb, 0x31,
            ],
        );
    }
    Ok(out)
}
pub fn lens_from_ipd(ipd: f32) -> Result<[f32; 6]> {
    if !ipd.is_finite() {
        return Err(Error::Coordinate);
    }
    let left = (ipd / 2.0) * 1000.0;
    let right = ((-ipd) / 2.0) * 1000.0;
    if !left.is_finite() || !right.is_finite() {
        return Err(Error::Coordinate);
    }
    Ok([left, 0.0, 0.0, right, 0.0, 0.0])
}
pub fn point_from_htc(point: [f32; 3]) -> Result<[f32; 3]> {
    let out = [-point[0] * 1000.0, point[1] * 1000.0, point[2] * 1000.0];
    if out.iter().any(|v| !v.is_finite()) {
        return Err(Error::Coordinate);
    }
    Ok(out)
}
