//! Independently decoded legacy TVM NDArray archive. No TVM runtime required.
use super::Error;
use crate::inference::{all_finite, MAX_ELEMENTS};
use std::collections::BTreeMap;

pub const MAX_BYTES: usize = 512 * 1024 * 1024;
pub(super) struct Tensor {
    pub shape: Vec<usize>,
    pub values: Vec<f32>,
}
struct Reader<'a> {
    bytes: &'a [u8],
    pos: usize,
}
impl<'a> Reader<'a> {
    fn take(&mut self, n: usize) -> Result<&'a [u8], Error> {
        let end = self.pos.checked_add(n).ok_or(Error::Parameters)?;
        let value = self.bytes.get(self.pos..end).ok_or(Error::Parameters)?;
        self.pos = end;
        Ok(value)
    }
    fn u64(&mut self) -> Result<u64, Error> {
        Ok(u64::from_le_bytes(self.take(8)?.try_into().unwrap()))
    }
    fn count(&mut self, max: usize) -> Result<usize, Error> {
        usize::try_from(self.u64()?)
            .ok()
            .filter(|&v| v <= max)
            .ok_or(Error::Parameters)
    }
    fn i32(&mut self) -> Result<i32, Error> {
        Ok(i32::from_le_bytes(self.take(4)?.try_into().unwrap()))
    }
}
pub(super) fn parse(bytes: &[u8]) -> Result<BTreeMap<String, Tensor>, Error> {
    if bytes.len() > MAX_BYTES {
        return Err(Error::Parameters);
    }
    let mut r = Reader { bytes, pos: 0 };
    if r.u64()? != 0xF7E58D4F05049CB7 || r.u64()? != 0 {
        return Err(Error::Parameters);
    }
    let count = r.count(1024)?;
    let mut names = Vec::new();
    for _ in 0..count {
        let len = r.count(4096)?;
        let name = std::str::from_utf8(r.take(len)?)
            .map_err(|_| Error::Parameters)?
            .to_owned();
        if name.is_empty() || names.contains(&name) {
            return Err(Error::Parameters);
        }
        names.push(name);
    }
    if r.count(1024)? != count {
        return Err(Error::Parameters);
    }
    let mut tensors = BTreeMap::new();
    for name in names {
        if r.u64()? != 0xDD5E40F096B4A13F || r.u64()? != 0 || r.i32()? != 1 || r.i32()? != 0 {
            return Err(Error::Parameters);
        }
        let ndim = r.i32()?;
        if !(1..=8).contains(&ndim) || r.take(4)? != [2, 32, 1, 0] {
            return Err(Error::Parameters);
        }
        let mut shape = Vec::new();
        let mut elements = 1usize;
        for _ in 0..ndim {
            let dim = r.count(MAX_ELEMENTS)?;
            elements = elements
                .checked_mul(dim)
                .filter(|&n| dim > 0 && n <= MAX_ELEMENTS)
                .ok_or(Error::Parameters)?;
            shape.push(dim);
        }
        let nbytes = r.count(MAX_BYTES)?;
        if nbytes != elements * 4 {
            return Err(Error::Parameters);
        }
        let payload = r.take(nbytes)?;
        let mut values = Vec::new();
        values
            .try_reserve_exact(elements)
            .map_err(|_| Error::Allocation)?;
        values.extend(
            payload
                .as_chunks::<4>()
                .0
                .iter()
                .map(|v| f32::from_le_bytes(*v)),
        );
        if !all_finite(&values) {
            return Err(Error::NonFinite);
        }
        tensors.insert(name, Tensor { shape, values });
    }
    if r.pos != bytes.len() {
        return Err(Error::Parameters);
    }
    Ok(tensors)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn archive() -> Vec<u8> {
        let mut b = Vec::new();
        for n in [0xF7E58D4F05049CB7u64, 0, 1, 1] {
            b.extend(n.to_le_bytes());
        }
        b.extend(b"w");
        for n in [1u64, 0xDD5E40F096B4A13F, 0] {
            b.extend(n.to_le_bytes());
        }
        for n in [1i32, 0, 1] {
            b.extend(n.to_le_bytes());
        }
        b.extend([2, 32, 1, 0]);
        for n in [2u64, 8] {
            b.extend(n.to_le_bytes());
        }
        b.extend(1.5f32.to_le_bytes());
        b.extend((-2.0f32).to_le_bytes());
        b
    }
    #[test]
    fn owns_little_endian_weights_and_rejects_truncation() {
        let b = archive();
        let tensors = parse(&b).unwrap();
        assert_eq!(tensors["w"].shape, [2]);
        assert_eq!(tensors["w"].values, [1.5, -2.0]);
        for end in 0..b.len() {
            assert!(parse(&b[..end]).is_err(), "{end}");
        }
        let mut bad = b.clone();
        bad.push(0);
        assert!(parse(&bad).is_err());
        for offset in [0, 8, 16, 24, 33, 41, 49, 57, 61, 65, 69, 77, 85] {
            let mut bad = b.clone();
            bad[offset] = 255;
            assert!(parse(&bad).is_err(), "{offset}");
        }
        let mut bad = b;
        let n = bad.len();
        bad[n - 4..].copy_from_slice(&f32::NAN.to_le_bytes());
        assert!(matches!(parse(&bad), Err(Error::NonFinite)));
    }
}
