//! Bounded Tobii typed event decoding. No device access or inferred field units.
//! Field order, duplicates, metadata and float32 rounding are retained.
mod records;
#[cfg(test)]
mod tests;
pub use records::*;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Wearable,
    Foveated,
    Image,
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(i32)]
pub enum Error {
    UnknownField = 10,
    Truncated = 11,
    Type = 12,
    Descriptor = 13,
    SkipDescriptor = 14,
    Nesting = 15,
    ImageList = 16,
    ImageBlob = 17,
    PayloadBound = 18,
    FieldList = 19,
    TrailingPayload = 20,
    FieldCount = 21,
    FieldSize = 22,
    CanonicalList = 23,
    CanonicalField = 24,
    TrailingFields = 25,
    FieldType = 26,
    UnknownWearable = 27,
    EnumType = 28,
    RegionCount = 29,
    LedCount = 30,
    BlobSize = 31,
    ImageField = 32,
    ImageGeometry = 33,
    RegionOverflow = 34,
    RegionBounds = 35,
    ImageProfile = 36,
    MissingRegion = 37,
    CallbackSize = 38,
    Transform = 39,
}
type Result<T> = std::result::Result<T, Error>;

#[derive(Debug, Clone, PartialEq)]
pub struct Region {
    pub first: u32,
    pub x: f32,
    pub y: f32,
    pub remaining: [u32; 6],
}
#[derive(Debug, Clone, PartialEq)]
pub struct Led {
    pub values: [u32; 3],
    pub intensity: f32,
}
#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    U64(u64),
    U32(u32),
    Scalar(f32),
    Vec2([f32; 2]),
    Vec3([f32; 3]),
    Regions(u32, Vec<Region>),
    Leds(u32, Vec<Led>),
    Blob(Vec<u8>),
}
#[derive(Debug, Clone, PartialEq)]
pub struct Field {
    pub id: u32,
    pub value: Value,
}

#[derive(Clone, Copy)]
enum Shape {
    U64,
    U32,
    Scalar,
    Vec2(bool),
    Vec3,
    Regions,
    Leds,
    Blob,
}
fn shape(kind: Kind, id: u32) -> Result<Shape> {
    Ok(match (kind, id) {
        (_, 1) => Shape::U64,
        (Kind::Wearable, 2 | 4 | 8 | 10 | 18 | 20) | (Kind::Foveated, 3..=5) => Shape::Vec3,
        (Kind::Wearable, 6 | 7 | 12 | 13 | 29) | (Kind::Foveated, 6) => Shape::Scalar,
        (Kind::Wearable, 16 | 17) => Shape::Vec2(true),
        (Kind::Wearable, 23 | 25) => Shape::Vec2(false),
        (Kind::Wearable, 1..=33) | (Kind::Foveated, 2) => Shape::U32,
        (Kind::Image, 8) => Shape::Regions,
        (Kind::Image, 14) => Shape::Leds,
        (Kind::Image, 15) => Shape::Blob,
        (Kind::Image, 2..=13) => Shape::U32,
        _ => return Err(Error::UnknownField),
    })
}

struct Reader<'a> {
    rest: &'a [u8],
}
impl<'a> Reader<'a> {
    fn take(&mut self, n: usize) -> Result<&'a [u8]> {
        if n > self.rest.len() {
            return Err(Error::Truncated);
        }
        let (value, rest) = self.rest.split_at(n);
        self.rest = rest;
        Ok(value)
    }
    fn word(&mut self) -> Result<u32> {
        Ok(u32::from_be_bytes(self.take(4)?.try_into().unwrap()))
    }
    fn le_word(&mut self) -> Result<u32> {
        Ok(u32::from_le_bytes(self.take(4)?.try_into().unwrap()))
    }
    fn typed(&mut self, tag: u8, size: usize) -> Result<&'a [u8]> {
        let actual = self.take(1)?[0];
        let length = self.word()? as usize;
        if actual != tag || length != size {
            return Err(Error::Type);
        }
        self.take(size)
    }
    fn uint(&mut self, tag: u8) -> Result<u32> {
        Ok(u32::from_be_bytes(self.typed(tag, 4)?.try_into().unwrap()))
    }
    fn descriptor(&mut self, expected: u32) -> Result<()> {
        if self.uint(5)? != expected {
            return Err(Error::Descriptor);
        }
        Ok(())
    }
    fn fixed(&mut self, wide: bool) -> Result<f32> {
        Ok(if wide {
            let raw = i64::from_be_bytes(self.typed(4, 8)?.try_into().unwrap());
            (raw as f64 * (1.0 / 4398046511104.0)) as f32
        } else {
            let raw = i32::from_be_bytes(self.typed(3, 4)?.try_into().unwrap());
            (raw as f32) * (1.0 / 65536.0)
        })
    }
    fn skip(&mut self) -> Result<()> {
        let mut pending = vec![1u32];
        while let Some(count) = pending.last_mut() {
            if *count == 0 {
                pending.pop();
                continue;
            }
            *count -= 1;
            let tag = self.take(1)?[0];
            let length = self.word()? as usize;
            if tag == 5 {
                if length != 4 {
                    return Err(Error::SkipDescriptor);
                }
                let children = (self.word()? >> 16) & 0xfff;
                if children != 0 {
                    if pending.len() >= 64 {
                        return Err(Error::Nesting);
                    }
                    pending.push(children);
                }
            } else {
                self.take(length)?;
            }
        }
        Ok(())
    }
    fn list(&mut self) -> Result<(u32, u32)> {
        let descriptor = self.uint(5)?;
        let count = (descriptor >> 16) & 0xfff;
        if descriptor & 0xffff != 0x100 || !(1..=65).contains(&count) {
            return Err(Error::ImageList);
        }
        Ok((self.uint(2)?, count - 1))
    }
    fn value(&mut self, shape: Shape) -> Result<Value> {
        Ok(match shape {
            Shape::U64 => Value::U64(u64::from_be_bytes(self.typed(6, 8)?.try_into().unwrap())),
            Shape::U32 => Value::U32(self.uint(2)?),
            Shape::Scalar => Value::Scalar(self.fixed(false)?),
            Shape::Vec2(wide) => {
                self.descriptor(if wide { 0x21f40 } else { 0x21f43 })?;
                Value::Vec2([self.fixed(wide)?, self.fixed(wide)?])
            }
            Shape::Vec3 => {
                self.descriptor(0x31f42)?;
                Value::Vec3([self.fixed(false)?, self.fixed(false)?, self.fixed(false)?])
            }
            Shape::Regions => {
                let (metadata, count) = self.list()?;
                let mut items = Vec::new();
                for _ in 0..count {
                    self.descriptor(0x932c8)?;
                    let first = self.uint(2)?;
                    let x = self.fixed(false)?;
                    let y = self.fixed(false)?;
                    let mut remaining = [0; 6];
                    for v in &mut remaining {
                        *v = self.uint(2)?;
                    }
                    items.push(Region {
                        first,
                        x,
                        y,
                        remaining,
                    });
                }
                Value::Regions(metadata, items)
            }
            Shape::Leds => {
                let (metadata, count) = self.list()?;
                let mut items = Vec::new();
                for _ in 0..count {
                    self.descriptor(0x42ee0)?;
                    items.push(Led {
                        values: [self.uint(2)?, self.uint(2)?, self.uint(2)?],
                        intensity: self.fixed(false)?,
                    });
                }
                Value::Leds(metadata, items)
            }
            Shape::Blob => {
                let marker = self.take(1)?[0];
                let enclosing = self.word()?;
                let size = self.word()?;
                if marker != 0x15 || size > 262144 || enclosing != size + 4 {
                    return Err(Error::ImageBlob);
                }
                Value::Blob(self.take(size as usize)?.to_vec())
            }
        })
    }
}

pub fn decode(kind: Kind, data: &[u8]) -> Result<Vec<Field>> {
    let limit = if kind == Kind::Image { 262144 } else { 65536 };
    if data.len() > limit {
        return Err(Error::PayloadBound);
    }
    let mut r = Reader { rest: data };
    let header = r.uint(5)?;
    let count = (header >> 16) & 0xfff;
    if header & 0xffff != 0xbb8 || count > 256 {
        return Err(Error::FieldList);
    }
    let mut fields = Vec::new();
    for _ in 0..count {
        r.descriptor(0x20bb9)?;
        let id = r.uint(2)?;
        match shape(kind, id) {
            Ok(shape) => fields.push(Field {
                id,
                value: r.value(shape)?,
            }),
            Err(_) => r.skip()?,
        }
    }
    if !r.rest.is_empty() {
        return Err(Error::TrailingPayload);
    }
    Ok(fields)
}

/// Migration representation: little-endian count, then (id, size, value).
/// Values use source scalar widths, lists have metadata/count and fixed items.
pub fn pack_fields(fields: &[Field]) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    out.extend(
        u32::try_from(fields.len())
            .map_err(|_| Error::FieldCount)?
            .to_le_bytes(),
    );
    for field in fields {
        out.extend(field.id.to_le_bytes());
        let size_at = out.len();
        out.extend([0; 4]);
        match &field.value {
            Value::U64(v) => out.extend(v.to_le_bytes()),
            Value::U32(v) => out.extend(v.to_le_bytes()),
            Value::Scalar(v) => out.extend(v.to_le_bytes()),
            Value::Vec2(v) => {
                for x in v {
                    out.extend(x.to_le_bytes());
                }
            }
            Value::Vec3(v) => {
                for x in v {
                    out.extend(x.to_le_bytes());
                }
            }
            Value::Regions(metadata, items) => {
                out.extend(metadata.to_le_bytes());
                out.extend((items.len() as u32).to_le_bytes());
                for item in items {
                    out.extend(item.first.to_le_bytes());
                    out.extend(item.x.to_le_bytes());
                    out.extend(item.y.to_le_bytes());
                    for v in item.remaining {
                        out.extend(v.to_le_bytes());
                    }
                }
            }
            Value::Leds(metadata, items) => {
                out.extend(metadata.to_le_bytes());
                out.extend((items.len() as u32).to_le_bytes());
                for item in items {
                    for v in item.values {
                        out.extend(v.to_le_bytes());
                    }
                    out.extend(item.intensity.to_le_bytes());
                }
            }
            Value::Blob(v) => out.extend(v),
        }
        let size = u32::try_from(out.len() - size_at - 4).map_err(|_| Error::FieldSize)?;
        out[size_at..size_at + 4].copy_from_slice(&size.to_le_bytes());
    }
    Ok(out)
}

pub fn unpack_fields(kind: Kind, data: &[u8]) -> Result<Vec<Field>> {
    let mut r = Reader { rest: data };
    let count = r.le_word()?;
    let mut fields = Vec::new();
    // Never reserve from an untrusted count; consumption bounds each allocation.
    for _ in 0..count {
        let id = r.le_word()?;
        let size = r.le_word()? as usize;
        let bytes = r.take(size)?;
        let mut v = Reader { rest: bytes };
        let shape = match shape(kind, id) {
            Ok(value) => value,
            Err(_) if kind == Kind::Foveated => continue,
            Err(e) => return Err(e),
        };
        let value = match shape {
            Shape::U64 => Value::U64(u64::from_le_bytes(v.take(8)?.try_into().unwrap())),
            Shape::U32 => Value::U32(v.le_word()?),
            Shape::Scalar => Value::Scalar(f32::from_bits(v.le_word()?)),
            Shape::Vec2(_) => {
                Value::Vec2([f32::from_bits(v.le_word()?), f32::from_bits(v.le_word()?)])
            }
            Shape::Vec3 => Value::Vec3([
                f32::from_bits(v.le_word()?),
                f32::from_bits(v.le_word()?),
                f32::from_bits(v.le_word()?),
            ]),
            Shape::Blob => {
                v.rest = &[];
                Value::Blob(bytes.to_vec())
            }
            Shape::Regions | Shape::Leds => {
                let metadata = v.le_word()?;
                let n = v.le_word()?;
                let width = if matches!(shape, Shape::Regions) {
                    36
                } else {
                    16
                };
                if n as usize != v.rest.len() / width || !v.rest.len().is_multiple_of(width) {
                    return Err(Error::CanonicalList);
                }
                if matches!(shape, Shape::Regions) {
                    let mut items = Vec::new();
                    for _ in 0..n {
                        let first = v.le_word()?;
                        let x = f32::from_bits(v.le_word()?);
                        let y = f32::from_bits(v.le_word()?);
                        let mut remaining = [0; 6];
                        for x in &mut remaining {
                            *x = v.le_word()?;
                        }
                        items.push(Region {
                            first,
                            x,
                            y,
                            remaining,
                        });
                    }
                    Value::Regions(metadata, items)
                } else {
                    let mut items = Vec::new();
                    for _ in 0..n {
                        items.push(Led {
                            values: [v.le_word()?, v.le_word()?, v.le_word()?],
                            intensity: f32::from_bits(v.le_word()?),
                        });
                    }
                    Value::Leds(metadata, items)
                }
            }
        };
        if !v.rest.is_empty() {
            return Err(Error::CanonicalField);
        }
        fields.push(Field { id, value });
    }
    if !r.rest.is_empty() {
        return Err(Error::TrailingFields);
    }
    Ok(fields)
}
