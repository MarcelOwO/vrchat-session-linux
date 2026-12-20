use super::*;
use std::io::Cursor;
fn recording() -> Vec<u8> {
    let mut raw = b"SRLREPL1".to_vec();
    raw.extend(RECORD_BYTES.to_le_bytes());
    raw.extend(1u32.to_le_bytes());
    raw.extend(3u32.to_le_bytes());
    raw.extend(7u32.to_le_bytes());
    raw.extend(123u64.to_le_bytes());
    raw.extend(456u64.to_le_bytes());
    raw.extend(2u32.to_le_bytes());
    raw.extend(1u32.to_le_bytes());
    raw.extend(vec![19; 320000]);
    raw
}
#[test]
fn one_record_preserves_raw_camera_metadata_then_eof() {
    let mut r = Replay::new(Cursor::new(recording())).unwrap();
    let f = r.read().unwrap().unwrap();
    assert_eq!(
        (
            f.sequence,
            f.device_sequence,
            f.host_ns,
            f.device_ns,
            f.source
        ),
        (3, 7, 123, Some(456), 2)
    );
    assert_eq!(f.pixels, vec![19; 320000]);
    assert!(r.read().unwrap().is_none());
    r.close().unwrap();
    assert!(matches!(r.read(), Err(Error::Closed)));
}
#[test]
fn malformed_or_unbounded_headers_fail() {
    for (offset, value) in [(0, 0), (8, 0), (12, 0), (15, 255)] {
        let mut raw = recording();
        raw[offset] = value;
        assert!(Replay::new(Cursor::new(raw)).is_err());
    }
}
#[test]
fn short_trailing_and_reserved_metadata_fail() {
    let mut short = recording();
    short.pop();
    assert!(Replay::new(Cursor::new(short)).unwrap().read().is_err());
    for offset in [40, 44] {
        let mut raw = recording();
        raw[offset] = 255;
        assert!(Replay::new(Cursor::new(raw)).unwrap().read().is_err());
    }
    let mut raw = recording();
    raw.push(0);
    let mut r = Replay::new(Cursor::new(raw)).unwrap();
    r.read().unwrap();
    assert!(r.read().is_err());
}
#[test]
fn missing_device_timestamp_is_preserved() {
    let mut raw = recording();
    raw[44] = 0;
    let f = Replay::new(Cursor::new(raw))
        .unwrap()
        .read()
        .unwrap()
        .unwrap();
    assert_eq!(f.device_ns, None);
}
