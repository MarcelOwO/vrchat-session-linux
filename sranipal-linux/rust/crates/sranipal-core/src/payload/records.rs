//! Source intermediate records and limited-image sampling (not SDK layouts).
use super::{Error, Field, Kind, Result, Value};

fn put(record: &mut [u8], offset: usize, bytes: &[u8]) {
    record[offset..offset + bytes.len()].copy_from_slice(bytes);
}
fn u32_at(record: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(record[offset..offset + 4].try_into().unwrap())
}
fn store(record: &mut [u8], offset: usize, value: u32) {
    put(record, offset, &value.to_le_bytes());
}

const WEARABLE_OFFSETS: [usize; 34] = [
    0, 0, 0x10, 0x1c, 0x20, 0x2c, 0x30, 0x34, 0x54, 0x60, 0x64, 0x70, 0x74, 0x78, 0xc, 8, 0x38,
    0x7c, 0xb4, 0xb0, 0xa0, 0x9c, 0x40, 0x44, 0x84, 0x88, 0xc0, 0xc4, 0xc8, 0xcc, 0x4c, 0x50, 0x90,
    0x94,
];

fn scalar_field(kind: Kind, field: &Field, record: &mut [u8], offset: usize) -> Result<()> {
    use super::Shape;
    match (super::shape(kind, field.id)?, &field.value) {
        (Shape::U64, Value::U64(v)) => put(record, offset, &v.to_le_bytes()),
        (Shape::U32, Value::U32(v)) => put(record, offset, &v.to_le_bytes()),
        (Shape::Scalar, Value::Scalar(v)) => put(record, offset, &v.to_le_bytes()),
        (Shape::Vec2(_), Value::Vec2(v)) => {
            for (i, x) in v.iter().enumerate() {
                put(record, offset + 4 * i, &x.to_le_bytes());
            }
        }
        (Shape::Vec3, Value::Vec3(v)) => {
            for (i, x) in v.iter().enumerate() {
                put(record, offset + 4 * i, &x.to_le_bytes());
            }
        }
        _ => return Err(Error::FieldType),
    }
    Ok(())
}

pub fn wearable_record(fields: &[Field]) -> Result<[u8; 208]> {
    let mut record = [0; 208];
    for field in fields {
        if !(1..=33).contains(&field.id) {
            return Err(Error::UnknownWearable);
        }
        scalar_field(
            Kind::Wearable,
            field,
            &mut record,
            WEARABLE_OFFSETS[field.id as usize],
        )?;
        if field.id == 18 {
            store(&mut record, 0xac, 1);
        }
        if field.id == 20 {
            store(&mut record, 0x98, 1);
        }
    }
    Ok(record)
}

pub fn foveated_record(fields: &[Field]) -> Result<[u8; 56]> {
    let mut record = [0; 56];
    for field in fields {
        let offset = match field.id {
            1 => 0,
            2 => {
                let Value::U32(code) = field.value else {
                    return Err(Error::EnumType);
                };
                if code > 2 {
                    continue;
                }
                8
            }
            3..=5 => 12 + 12 * (field.id as usize - 3),
            6 => 48,
            _ => continue,
        };
        scalar_field(Kind::Foveated, field, &mut record, offset)?;
    }
    Ok(record)
}

pub fn wearable_callback(native: &[u8; 208], initial: [u8; 252]) -> [u8; 252] {
    let mut out = initial;
    put(&mut out, 0, &native[..16]);
    for (src, dst) in [(0x10, 0x10), (0x54, 0x58)] {
        store(&mut out, dst, u32::from(u32_at(native, src + 12) != 0));
        put(&mut out, dst + 4, &native[src..src + 12]);
        store(&mut out, dst + 16, u32::from(u32_at(native, src + 28) != 0));
        put(&mut out, dst + 20, &native[src + 16..src + 28]);
        for (test, source, dest, width) in [(32, 32, 32, 4), (36, 36, 40, 4), (44, 40, 48, 8)] {
            store(
                &mut out,
                dst + dest,
                u32::from(f32::from_bits(u32_at(native, src + test)) >= 0.0),
            );
            put(
                &mut out,
                dst + dest + 4,
                &native[src + source..src + source + width],
            );
        }
        store(&mut out, dst + 60, u32::from(u32_at(native, src + 48) != 0));
        for axis in 0..2 {
            let value = f32::from_bits(u32_at(native, src + 52 + axis * 4));
            // Ordered source clamps leave NaNs and negative zero unchanged.
            // Wire-decoded Q16 inputs are always finite.
            let bits = value.clamp(0.0, 1.0).to_bits();
            store(&mut out, dst + 64 + axis * 4, bits);
        }
    }
    for (src, dst) in [(0x9c, 0xa0), (0xb0, 0xb0)] {
        store(&mut out, dst, u32::from(u32_at(native, src) != 0));
        put(&mut out, dst + 4, &native[src + 4..src + 16]);
    }
    store(&mut out, 0xc0, u32::from(u32_at(native, 0xc8) != 0));
    put(&mut out, 0xc4, &native[0xcc..0xd0]);
    let mut count = 0;
    if u32_at(native, 0xc0) != 0 {
        store(&mut out, 0xc8, 0);
        count = 1;
    }
    store(&mut out, 0xf4, count);
    let second = u32_at(native, 0xc4) != 0;
    if second {
        store(&mut out, 0xc8 + 4 * count as usize, 4);
        count += 1;
    }
    store(&mut out, 0xf8, u32::from(second));
    store(&mut out, 0xf0, count);
    out
}

pub fn foveated_callback(native: &[u8; 56], initial: [u8; 52]) -> [u8; 52] {
    let mut out = initial;
    put(&mut out, 0, &native[..8]);
    let code = u32_at(native, 8);
    if code <= 2 {
        store(&mut out, 8, code);
    }
    out[12..36].fill(0);
    put(&mut out, 36, &native[36..52]);
    out
}

#[derive(Debug, Clone, PartialEq)]
pub struct ImageCollection {
    pub record: [u8; 0x5a8],
    pub blob: Vec<u8>,
}
pub fn image_collection(fields: &[Field]) -> Result<ImageCollection> {
    let mut record = [0; 0x5a8];
    let mut blob = Vec::new();
    for field in fields {
        match (field.id, &field.value) {
            (1..=7 | 9..=13, _) => {
                let offset = match field.id {
                    1 => 0,
                    2..=7 => 8 + 4 * (field.id as usize - 2),
                    _ => 0x18c + 4 * (field.id as usize - 9),
                };
                scalar_field(Kind::Image, field, &mut record, offset)?;
            }
            (8, Value::Regions(_, items)) => {
                if items.len() > 10 {
                    return Err(Error::RegionCount);
                }
                store(&mut record, 0x20, items.len() as u32);
                for (i, item) in items.iter().enumerate() {
                    let offset = 0x24 + 36 * i;
                    store(&mut record, offset, item.first);
                    store(&mut record, offset + 4, item.x.to_bits());
                    store(&mut record, offset + 8, item.y.to_bits());
                    for (j, value) in item.remaining.iter().enumerate() {
                        store(&mut record, offset + 12 + j * 4, *value);
                    }
                }
            }
            (14, Value::Leds(_, items)) => {
                if items.len() > 64 {
                    return Err(Error::LedCount);
                }
                store(&mut record, 0x1a0, items.len() as u32);
                for (i, item) in items.iter().enumerate() {
                    let offset = 0x1a4 + 16 * i;
                    for (j, value) in item.values.iter().enumerate() {
                        store(&mut record, offset + j * 4, *value);
                    }
                    store(&mut record, offset + 12, item.intensity.to_bits());
                }
            }
            (15, Value::Blob(value)) => {
                store(
                    &mut record,
                    0x5a4,
                    u32::try_from(value.len()).map_err(|_| Error::BlobSize)?,
                );
                blob.clone_from(value);
            }
            _ => return Err(Error::ImageField),
        }
    }
    Ok(ImageCollection { record, blob })
}

#[derive(Debug, Clone, Copy)]
pub struct LimitedRegion {
    pub eye: u64,
    pub width: u64,
    pub height: u64,
    pub stride: u64,
    pub offset: u64,
    pub bits: u64,
}
pub fn sample_region(data: &[u8], region: LimitedRegion) -> Result<[u8; 10000]> {
    let LimitedRegion {
        eye,
        width,
        height,
        stride,
        offset,
        bits,
    } = region;
    if eye > 1 || width != 200 || height != 200 || bits != 8 || stride < 200 {
        return Err(Error::ImageGeometry);
    }
    let total = stride.checked_mul(height).ok_or(Error::RegionOverflow)?;
    let end = stride
        .checked_mul(198)
        .and_then(|n| n.checked_add(offset))
        .and_then(|n| n.checked_add(199))
        .ok_or(Error::RegionOverflow)?;
    if total > data.len() as u64 || end > data.len() as u64 {
        return Err(Error::RegionBounds);
    }
    let mut out = [0; 10000];
    for row in 0..100 {
        for col in 0..100 {
            out[row * 100 + col] = data[offset as usize + row * 2 * stride as usize + col * 2];
        }
    }
    Ok(out)
}
#[derive(Debug, Clone, PartialEq)]
pub struct LimitedImage {
    pub eye: u32,
    pub sequence: u32,
    pub timestamp: u64,
    pub pixels: [u8; 10000],
}
pub fn limited_image(fields: &[Field]) -> Result<LimitedImage> {
    if [1, 2, 4, 8, 15]
        .iter()
        .any(|id| !fields.iter().any(|f| f.id == *id))
    {
        return Err(Error::ImageProfile);
    }
    let ImageCollection { record, blob } = image_collection(fields)?;
    if u32_at(&record, 0x20) == 0 {
        return Err(Error::MissingRegion);
    }
    let eye = u32_at(&record, 0x24);
    let region = LimitedRegion {
        eye: eye.into(),
        width: u32_at(&record, 0x38).into(),
        height: u32_at(&record, 0x3c).into(),
        stride: u32_at(&record, 0x40).into(),
        offset: u32_at(&record, 0x44).into(),
        bits: u32_at(&record, 8).into(),
    };
    Ok(LimitedImage {
        eye,
        sequence: u32_at(&record, 0x10),
        timestamp: u64::from_le_bytes(record[..8].try_into().unwrap()),
        pixels: sample_region(&blob, region)?,
    })
}
