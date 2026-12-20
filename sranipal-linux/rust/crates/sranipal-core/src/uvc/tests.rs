use super::*;
use std::collections::VecDeque;
#[derive(Default)]
struct Io {
    writes: VecDeque<(i32, Vec<u8>)>,
    reads: VecDeque<(i32, Vec<u8>)>,
    seen: Vec<(bool, Vec<u8>)>,
    waits: u32,
    fail: bool,
}
impl PropertyIo for Io {
    type Failure = Error;
    fn call(&mut self, write: bool, report: &mut [u8]) -> Result<i32> {
        self.seen.push((write, report.to_vec()));
        if self.fail {
            return Err(Error::Report);
        }
        let (status, raw) = if write {
            self.writes.pop_front()
        } else {
            self.reads.pop_front()
        }
        .ok_or(Error::Report)?;
        if raw.len() != report.len() {
            return Err(Error::Report);
        }
        report.copy_from_slice(&raw);
        Ok(status)
    }
    fn wait_ms(&mut self) -> Result<()> {
        self.waits += 1;
        Ok(())
    }
}
fn descriptors() -> Vec<u8> {
    let mut d = vec![
        9, 2, 44, 0, 1, 1, 0, 128, 50, 9, 4, 0, 0, 0, 14, 1, 0, 0, 26, 0x24, 6, 6,
    ];
    d.extend(GUID);
    d.extend([2, 1, 1, 1, 3, 0]);
    d
}
#[test]
fn descriptor_scope_bounds_and_selection() {
    let raw = descriptors();
    let units = extensions(&raw).unwrap();
    assert_eq!(units.len(), 1);
    assert_eq!(units[0].unit, 6);
    assert!(units[0].supports(2));
    assert!(!units[0].supports(0));
    assert!(!units[0].supports(3));
    assert_eq!(select(&units, 1, None).unwrap(), units[0]);
    assert!(select(&units, 2, None).is_err());
    assert!(select(&units, 1, Some(1)).is_err());
    assert!(select(&[units[0].clone(), units[0].clone()], 1, None).is_err());
    for end in 1..raw.len() {
        assert!(extensions(&raw[..end]).is_err());
    }
    assert!(extensions(&vec![0; 1024 * 1024 + 1]).is_err());
    let mut streaming = raw;
    streaming[15] = 2;
    assert!(extensions(&streaming).unwrap().is_empty());
}
#[test]
fn source_report_bytes_and_padding() {
    for length in [64, 384] {
        for (address, value) in SETTINGS {
            let r = register_report(length, address, value).unwrap();
            assert_eq!(&r[..5], &[0x50, 0xab, 0x60, 1, 1]);
            assert_eq!(&r[8..13], &[address, 0x90, 1, 0, 1]);
            assert_eq!(r[16], value);
            assert!(r[17..].iter().all(|v| *v == 0));
        }
        assert_eq!(
            &mode_report(length).unwrap()[..13],
            &[0x51, 0xa2, 0x60, 4, 1, 0x80, 0x18, 0x11, 0x14, 0x90, 1, 0, 1]
        );
        for enabled in [false, true] {
            let r = stream_report(length, enabled).unwrap();
            assert_eq!(&r[..4], &[0x50, 0x14, 0, enabled as u8]);
            assert!(r[4..].iter().all(|b| *b == 0));
        }
    }
}
#[test]
fn mutated_set_tail_and_carried_reads_match_exchange_order() {
    let request = vec![0x31; 64];
    let mut modified = vec![0x72; 64];
    modified[63] = 0xa5;
    let mut success = vec![0x19; 64];
    success[0] = 0x56;
    let mut io = Io::default();
    io.writes
        .extend([(1, modified.clone()), (0, modified.clone())]);
    io.reads.extend([(1, vec![0x55; 64]), (0, success.clone())]);
    let reply = exchange(&request, &mut io, false).unwrap();
    assert_eq!(
        (
            reply.status,
            reply.write_status,
            reply.writes,
            reply.reads,
            io.waits
        ),
        (0, 0, 2, 2, 2)
    );
    assert_eq!(io.seen[1].1, modified);
    assert_eq!(io.seen[2].1, vec![0; 64]);
    assert_eq!(io.seen[3].1, vec![0x55; 64]);
    assert_eq!(&reply.buffer[..63], &success[1..]);
    assert_eq!(reply.buffer[63], 0xa5);
    assert_eq!(reply.validated_mode(), Some(true));
}
#[test]
fn read_outer_reset_missing_marker_and_signed_failure_paths() {
    let request = vec![1; 64];
    let mut io = Io::default();
    io.writes.push_back((0, request.clone()));
    io.reads
        .extend((0..144).map(|_| (-2147467259, vec![0x56; 64])));
    let r = exchange(&request, &mut io, false).unwrap();
    assert_eq!((r.status, r.reads, io.waits), (-2147467259, 144, 143));
    assert_eq!(io.seen[13].1, vec![0; 64]);
    assert_eq!(r.validated_mode(), None);
    let mut io = Io::default();
    io.writes.push_back((0, request.clone()));
    io.reads.extend((0..12).map(|_| (0, vec![0x55; 64])));
    let r = exchange(&request, &mut io, false).unwrap();
    assert_eq!(
        (r.status, r.reads, r.last_marker, io.waits),
        (0, 12, 0x55, 11)
    );
    assert_eq!(r.validated_mode(), None);
}
#[test]
fn lower_helper_retries_preserve_buffers_but_errno_is_never_retried() {
    let request = vec![0; 64];
    let mut io = Io::default();
    io.writes.extend((0..12).map(|n| (1, vec![n; 64])));
    io.writes.push_back((0, vec![0xab; 64]));
    io.reads.push_back((0, vec![0x56; 64]));
    let r = exchange(&request, &mut io, true).unwrap();
    assert_eq!((r.writes, r.reads, io.waits, io.seen.len()), (2, 1, 12, 14));
    assert_eq!(io.seen[12].1, vec![11; 64]);
    let mut io = Io {
        fail: true,
        ..Io::default()
    };
    assert_eq!(exchange(&request, &mut io, true), Err(Error::Report));
    assert_eq!((io.seen.len(), io.waits), (1, 0));
}
