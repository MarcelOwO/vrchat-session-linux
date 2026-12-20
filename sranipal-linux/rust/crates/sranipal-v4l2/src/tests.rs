use super::*;
use std::{
    collections::{HashMap, VecDeque},
    ffi::CStr,
    sync::{Arc, Mutex},
};
struct Data {
    now: u64,
    stride: u32,
    count: u32,
    cap: u32,
    probe_width: u32,
    field: u32,
    bytesused: Option<u32>,
    character: bool,
    interface: PathBuf,
    files: HashMap<PathBuf, Vec<u8>>,
    frames: VecDeque<io::Result<[u8; 88]>>,
    polls: VecDeque<io::Result<i16>>,
    errors: HashMap<u64, i32>,
    events: Vec<String>,
    copy_error: bool,
    unmap_error: bool,
    close_error: bool,
    map_fail: Option<usize>,
    maps: usize,
    uvc_length: u16,
    uvc_info: u8,
    uvc_marker: u8,
    uvc_switch_marker: u8,
    uvc_mode: u8,
    uvc_calls: Vec<(u8, Vec<u8>)>,
    uvc_errors: HashMap<usize, i32>,
    uvc_last: Vec<u8>,
    waits: usize,
}
impl Default for Data {
    fn default() -> Self {
        let mut files = HashMap::new();
        for (path, value) in [
            ("/sys/dev/char/81:7/index", b"0\n".as_slice()),
            ("/sys/usb/1-2/idVendor", b"0BB4\n"),
            ("/sys/usb/1-2/idProduct", b"0321\n"),
            ("/sys/usb/1-2/serial", b"unit-A\n"),
        ] {
            files.insert(PathBuf::from(path), value.to_vec());
        }
        Self {
            now: 10_000_000_000,
            stride: 804,
            count: 2,
            cap: 0x04000001,
            probe_width: 400,
            field: 1,
            bytesused: None,
            character: true,
            interface: "/sys/usb/1-2/1-2:1.0".into(),
            files,
            frames: VecDeque::new(),
            polls: VecDeque::new(),
            errors: HashMap::new(),
            events: Vec::new(),
            copy_error: false,
            unmap_error: false,
            close_error: false,
            map_fail: None,
            maps: 0,
            uvc_length: 64,
            uvc_info: 3,
            uvc_marker: 0x56,
            uvc_switch_marker: 0x55,
            uvc_mode: 1,
            uvc_calls: Vec::new(),
            uvc_errors: HashMap::new(),
            uvc_last: Vec::new(),
            waits: 0,
        }
    }
}
#[derive(Clone, Default)]
struct Fake(Arc<Mutex<Data>>);
struct Map {
    fake: Fake,
    index: usize,
    length: usize,
    live: bool,
}
fn ioerr(n: i32) -> io::Error {
    io::Error::from_raw_os_error(n)
}
impl Mapping for Map {
    fn length(&self) -> usize {
        self.length
    }
    fn copy(&self, offset: usize, output: &mut [u8]) -> io::Result<()> {
        let mut d = self.fake.0.lock().unwrap();
        assert!(self.live);
        assert!(offset + output.len() <= self.length);
        d.events.push(format!("copy:{}", self.index));
        if d.copy_error {
            return Err(ioerr(libc::EIO));
        }
        for (n, b) in output.iter_mut().enumerate() {
            *b = ((offset + n) % 257) as u8;
        }
        Ok(())
    }
    fn unmap(&mut self) -> io::Result<()> {
        if self.live {
            self.live = false;
            let mut d = self.fake.0.lock().unwrap();
            d.events.push(format!("unmap:{}", self.index));
            if d.unmap_error {
                return Err(ioerr(libc::EINVAL));
            }
        }
        Ok(())
    }
}
impl Drop for Map {
    fn drop(&mut self) {
        let _ = self.unmap();
    }
}
impl Kernel for Fake {
    type Map = Map;
    fn open_readonly(&mut self, path: &CStr) -> io::Result<i32> {
        assert_eq!(path.to_bytes(), b"/dev/video7");
        self.0.lock().unwrap().events.push("open-readonly".into());
        Ok(7)
    }
    fn open(&mut self, path: &CStr) -> io::Result<i32> {
        assert_eq!(path.to_bytes(), b"/dev/video7");
        self.0.lock().unwrap().events.push("open".into());
        Ok(7)
    }
    fn device_number(&mut self, fd: i32) -> io::Result<(bool, u32, u32)> {
        assert_eq!(fd, 7);
        Ok((self.0.lock().unwrap().character, 81, 7))
    }
    fn ioctl(&mut self, fd: i32, command: u64, b: &mut [u8]) -> io::Result<()> {
        assert_eq!(fd, 7);
        let mut d = self.0.lock().unwrap();
        d.events.push(format!("ioctl:{command:x}"));
        if command == sys::QBUF {
            d.events.push(format!("q:{}", u32_at(b, 0)));
        }
        if let Some(e) = d.errors.get(&command) {
            return Err(ioerr(*e));
        }
        match command {
            sys::QUERYCAP => {
                put(b, 84, 0x80000000);
                put(b, 88, d.cap);
            }
            sys::S_FMT | sys::TRY_FMT => {
                assert_eq!(
                    [u32_at(b, 8), u32_at(b, 12), u32_at(b, 16)],
                    [400, 400, u32::from_le_bytes(*b"YUYV")]
                );
                put(b, 20, d.field);
                if command == sys::TRY_FMT {
                    put(b, 8, d.probe_width);
                }
                put(b, 24, d.stride);
                put(b, 28, d.bytesused.unwrap_or(d.stride * 400));
            }
            sys::REQBUFS => {
                assert_eq!((u32_at(b, 0), u32_at(b, 4), u32_at(b, 8)), (4, 1, 1));
                put(b, 0, d.count);
            }
            sys::QUERYBUF => {
                let n = u32_at(b, 0);
                put(b, 64, n * 0x100000);
                put(b, 72, d.stride * 400);
            }
            sys::QBUF => {}
            sys::DQBUF => {
                let frame = d
                    .frames
                    .pop_front()
                    .unwrap_or_else(|| Err(ioerr(libc::EAGAIN)))?;
                d.events.push(format!("dq:{}", u32_at(&frame, 0)));
                b.copy_from_slice(&frame);
            }
            sys::STREAMON | sys::STREAMOFF => assert_eq!(u32_at(b, 0), 1),
            sys::G_PARM => {
                put(b, 12, 1001);
                put(b, 16, 60000);
            }
            _ => panic!("unexpected ioctl"),
        }
        Ok(())
    }
    fn map(&mut self, fd: i32, length: usize, offset: u32) -> io::Result<Map> {
        assert_eq!(fd, 7);
        let mut d = self.0.lock().unwrap();
        let index = d.maps;
        assert_eq!(offset, index as u32 * 0x100000);
        d.events.push(format!("map:{index}"));
        if d.map_fail == Some(index) {
            return Err(ioerr(libc::ENOMEM));
        }
        d.maps += 1;
        Ok(Map {
            fake: self.clone(),
            index,
            length,
            live: true,
        })
    }
    fn poll(&mut self, fd: i32, ms: i32) -> io::Result<i16> {
        assert_eq!(fd, 7);
        let mut d = self.0.lock().unwrap();
        d.now += (ms as u64).min(50) * 1_000_000;
        if let Some(result) = d.polls.pop_front() {
            return result;
        }
        Ok(if d.frames.is_empty() { 0 } else { libc::POLLIN })
    }
    fn now_ns(&self) -> io::Result<u64> {
        Ok(self.0.lock().unwrap().now)
    }
    fn resolve(&mut self, path: &Path) -> io::Result<PathBuf> {
        assert_eq!(path, Path::new("/sys/dev/char/81:7/device"));
        Ok(self.0.lock().unwrap().interface.clone())
    }
    fn bytes(&mut self, path: &Path) -> io::Result<Vec<u8>> {
        self.0
            .lock()
            .unwrap()
            .files
            .get(path)
            .cloned()
            .ok_or_else(|| ioerr(libc::ENOENT))
    }
    fn uvc(&mut self, fd: i32, unit: u8, query: u8, data: &mut [u8]) -> io::Result<()> {
        assert_eq!((fd, unit), (7, 6));
        let mut d = self.0.lock().unwrap();
        assert!(!d.events.iter().any(|s| s == "close"));
        d.uvc_calls.push((query, data.to_vec()));
        d.events.push(format!("uvc:{query:x}"));
        if let Some(e) = d.uvc_errors.get(&d.uvc_calls.len()) {
            return Err(ioerr(*e));
        }
        match query {
            0x85 => data.copy_from_slice(&d.uvc_length.to_le_bytes()),
            0x86 => data[0] = d.uvc_info,
            1 => {
                assert_eq!(data.len(), d.uvc_length as usize);
                d.uvc_last = data.to_vec();
            }
            0x81 => {
                assert_eq!(data.len(), d.uvc_length as usize);
                data.fill(0);
                data[0] = if d.uvc_last[1] == 0x14 {
                    d.uvc_switch_marker
                } else {
                    d.uvc_marker
                };
                data[17] = d.uvc_mode;
            }
            _ => panic!("unexpected UVC query"),
        }
        Ok(())
    }
    fn delay_ms(&mut self) -> io::Result<()> {
        self.0.lock().unwrap().waits += 1;
        Ok(())
    }
    fn close(&mut self, fd: i32) -> io::Result<()> {
        assert_eq!(fd, 7);
        let mut d = self.0.lock().unwrap();
        d.events.push("close".into());
        if d.close_error {
            Err(ioerr(libc::EINTR))
        } else {
            Ok(())
        }
    }
}

mod sensor_tests;
fn candidate() -> Candidate {
    Candidate {
        node: "/dev/video7".into(),
        interface: "/sys/usb/1-2/1-2:1.0".into(),
        usb_id: Some("0bb4:0321".into()),
        name: "HTC Multimedia Camera".into(),
        index: Some(0),
        serial: Some(b"unit-A".to_vec()),
        sysfs: "/sys".into(),
    }
}
fn ready(f: &Fake) -> Device<Fake> {
    let mut d = Device::open(f.clone(), &candidate()).unwrap();
    d.prepare().unwrap();
    d.start().unwrap();
    d
}
fn frame(index: u32, sequence: u32) -> [u8; 88] {
    let mut b = Device::<Fake>::buffer(index);
    put(&mut b, 8, 804 * 400);
    put(&mut b, 12, 0x2000 | 0x10000);
    put(&mut b, 16, 1);
    put(&mut b, 56, sequence);
    b[24..32].copy_from_slice(&10i64.to_le_bytes());
    b[32..40].copy_from_slice(&1000i64.to_le_bytes());
    b
}
#[test]
fn identity_is_verified_before_any_configuration() {
    for case in 0..7 {
        let f = Fake::default();
        let mut c = candidate();
        match case {
            0 => c.interface = "/sys/other".into(),
            1 => c.usb_id = Some("0000:0000".into()),
            2 => c.serial = Some(b"other".to_vec()),
            3 => c.index = Some(1),
            4 => f.0.lock().unwrap().character = false,
            5 => f.0.lock().unwrap().cap = 1,
            _ => {
                f.0.lock()
                    .unwrap()
                    .files
                    .remove(Path::new("/sys/usb/1-2/idVendor"));
            }
        }
        assert!(Device::open(f.clone(), &c).is_err());
        let e = &f.0.lock().unwrap().events;
        assert_eq!(e.iter().filter(|x| x.as_str() == "close").count(), 1);
        assert!(!e.contains(&format!("ioctl:{:x}", sys::S_FMT)));
    }
    let f = Fake::default();
    let mut c = candidate();
    c.node = "/dev/null".into();
    assert!(Device::open(f.clone(), &c).is_err());
    assert!(f.0.lock().unwrap().events.is_empty());
}
#[test]
fn padded_copy_timestamps_latest_buffer_and_requeue_order() {
    let f = Fake::default();
    let mut d = ready(&f);
    f.0.lock()
        .unwrap()
        .frames
        .extend([Ok(frame(0, 9)), Ok(frame(1, 10))]);
    let sample = d.read(1.0).unwrap();
    assert_eq!(
        (
            sample.sequence,
            sample.device_sequence,
            sample.device_ns,
            sample.source
        ),
        (0, 10, Some(10_001_000_000), 2)
    );
    assert_eq!(sample.pixels.len(), 320000);
    for row in [0, 1, 399] {
        for col in [0, 799] {
            assert_eq!(
                sample.pixels[row * 800 + col],
                ((row * 804 + col) % 257) as u8
            );
        }
    }
    assert_eq!(d.stats.superseded, 1);
    assert_eq!(d.stats.age_ms, Some(49.0));
    let events = &f.0.lock().unwrap().events;
    let copy = events.iter().rposition(|s| s == "copy:1").unwrap();
    assert_eq!(
        &events[copy + 1..],
        [
            format!("ioctl:{:x}", sys::QBUF),
            "q:1".into(),
            format!("ioctl:{:x}", sys::QBUF),
            "q:0".into()
        ]
    );
}
#[test]
fn contiguous_copy_does_not_return_mapped_memory() {
    let f = Fake::default();
    f.0.lock().unwrap().stride = 800;
    let mut d = ready(&f);
    let mut b = frame(0, 1);
    put(&mut b, 8, 320000);
    put(&mut b, 12, 0);
    f.0.lock().unwrap().frames.push_back(Ok(b));
    let sample = d.read(1.).unwrap();
    d.close().unwrap();
    assert_eq!(sample.pixels[319999], (319999 % 257) as u8);
    assert_eq!(sample.device_ns, None);
    assert_eq!(sample.source, 1);
    assert_eq!(d.stats.age_ms, None);
}
#[test]
fn damage_short_wrap_gaps_and_discontinuities_are_counted() {
    let f = Fake::default();
    let mut d = ready(&f);
    for (seq, flags, used) in [
        (u32::MAX - 1, 0, 321600),
        (u32::MAX, 0x40, 321600),
        (0, 0, 0),
        (3, 0, 321600),
        (3, 0, 321600),
        (1, 0, 321600),
    ] {
        let mut b = frame(0, seq);
        put(&mut b, 12, flags);
        put(&mut b, 8, used);
        f.0.lock().unwrap().frames.push_back(Ok(b));
        let result = d.read(0.1);
        if flags != 0 || used == 0 {
            assert_eq!(result.unwrap_err().kind, Kind::Timeout);
        } else {
            result.unwrap();
        }
    }
    assert_eq!(
        (
            d.stats.damaged,
            d.stats.short,
            d.stats.missing,
            d.stats.discontinuities,
            d.stats.sequence
        ),
        (1, 1, 2, 2, 4)
    );
    assert_eq!(d.state, State::Streaming);
}
#[test]
fn timeout_interruptions_eagain_and_recovery_use_original_stream() {
    let f = Fake::default();
    let mut d = ready(&f);
    {
        let mut f = f.0.lock().unwrap();
        f.polls.push_back(Err(ioerr(libc::EINTR)));
        f.frames.push_back(Err(ioerr(libc::EAGAIN)));
    }
    assert_eq!(d.read(0.12).unwrap_err().kind, Kind::Timeout);
    assert_eq!(d.state, State::Streaming);
    f.0.lock().unwrap().frames.push_back(Ok(frame(0, 1)));
    assert_eq!(d.read(1.).unwrap().sequence, 0);
    assert_eq!(
        f.0.lock()
            .unwrap()
            .events
            .iter()
            .filter(|s| **s == format!("ioctl:{:x}", sys::STREAMON))
            .count(),
        1
    );
}
#[test]
fn malformed_frames_requeue_known_buffers_without_publication() {
    for case in 0..6 {
        let f = Fake::default();
        let mut d = ready(&f);
        let mut b = frame(0, 1);
        match case {
            0 => put(&mut b, 0, 99),
            1 => put(&mut b, 16, 2),
            2 => put(&mut b, 8, 999999),
            3 => b[32..40].copy_from_slice(&1_000_000i64.to_le_bytes()),
            4 => b[24..32].copy_from_slice(&i64::MAX.to_le_bytes()),
            _ => f.0.lock().unwrap().copy_error = true,
        }
        f.0.lock().unwrap().frames.push_back(Ok(b));
        assert!(d.read(1.).is_err());
        assert_eq!(d.state, State::Failed);
        assert_eq!(d.stats.sequence, 0);
        let n =
            f.0.lock()
                .unwrap()
                .events
                .iter()
                .filter(|s| s.as_str() == "q:0")
                .count();
        assert_eq!(n, if case == 0 { 1 } else { 2 });
    }
    let f = Fake::default();
    let mut d = ready(&f);
    f.0.lock()
        .unwrap()
        .frames
        .extend([Ok(frame(0, 1)), Ok(frame(0, 2))]);
    assert_eq!(d.read(1.).unwrap_err().kind, Kind::Frame);
    assert_eq!(
        f.0.lock()
            .unwrap()
            .events
            .iter()
            .filter(|s| s.as_str() == "q:0")
            .count(),
        2
    );
}
#[test]
fn every_owned_buffer_is_requeued_even_when_requeue_fails() {
    let f = Fake::default();
    let mut d = ready(&f);
    {
        let mut f = f.0.lock().unwrap();
        f.frames.extend([Ok(frame(0, 1)), Ok(frame(1, 2))]);
        f.errors.insert(sys::QBUF, libc::EIO);
    }
    assert_eq!(d.read(1.).unwrap_err().errno, libc::EIO);
    assert_eq!(d.stats.sequence, 0);
    let events = &f.0.lock().unwrap().events;
    assert!(events.ends_with(&[
        format!("ioctl:{:x}", sys::QBUF),
        "q:1".into(),
        format!("ioctl:{:x}", sys::QBUF),
        "q:0".into()
    ]));
}
#[test]
fn partial_setup_and_failed_start_retire_each_resource_once() {
    for case in 0..7 {
        let f = Fake::default();
        let mut d = Device::open(f.clone(), &candidate()).unwrap();
        {
            let mut f = f.0.lock().unwrap();
            match case {
                0 => f.field = 2,
                1 => f.stride = 799,
                2 => f.count = 33,
                3 => f.bytesused = Some(1),
                4 => f.map_fail = Some(1),
                5 => {
                    f.errors.insert(sys::QBUF, libc::EIO);
                }
                _ => {
                    f.errors.insert(sys::STREAMON, libc::EIO);
                }
            }
        }
        assert!(d.prepare().and_then(|_| d.start()).is_err());
        d.close().unwrap();
        d.close().unwrap();
        drop(d);
        let f = f.0.lock().unwrap();
        assert_eq!(f.events.iter().filter(|e| e.as_str() == "close").count(), 1);
        assert_eq!(
            f.events.iter().filter(|e| e.starts_with("unmap:")).count(),
            f.maps
        );
    }
}
#[test]
fn cleanup_closes_before_unmap_if_stop_fails_and_keeps_first_error() {
    let f = Fake::default();
    let mut d = ready(&f);
    {
        let mut f = f.0.lock().unwrap();
        f.errors.insert(sys::STREAMOFF, libc::EIO);
        f.unmap_error = true;
        f.close_error = true;
    }
    assert_eq!(d.close().unwrap_err().errno, libc::EIO);
    d.close().unwrap();
    drop(d);
    let f = f.0.lock().unwrap();
    let close = f.events.iter().position(|e| e == "close").unwrap();
    let unmap = f
        .events
        .iter()
        .position(|e| e.starts_with("unmap:"))
        .unwrap();
    assert!(close < unmap);
    assert_eq!(f.events.iter().filter(|e| e.as_str() == "close").count(), 1);
    assert_eq!(
        f.events.iter().filter(|e| e.starts_with("unmap:")).count(),
        2
    );
}
#[test]
fn state_guards_poll_errors_fps_and_syscall_bounds() {
    let f = Fake::default();
    let mut d = Device::open(f.clone(), &candidate()).unwrap();
    assert_eq!(d.start().unwrap_err().kind, Kind::State);
    assert_eq!(d.read(1.).unwrap_err().kind, Kind::State);
    assert_eq!(d.fps(), Some(60000. / 1001.));
    d.prepare().unwrap();
    d.start().unwrap();
    f.0.lock().unwrap().polls.push_back(Ok(libc::POLLHUP));
    assert_eq!(d.read(1.).unwrap_err().kind, Kind::Frame);
    d.close().unwrap();
    assert_eq!(d.fps(), None);
    let mut sys = sys::System;
    assert_eq!(
        sys.ioctl(-1, sys::QBUF, &mut [0; 87])
            .unwrap_err()
            .raw_os_error(),
        Some(libc::EINVAL)
    );
    assert_eq!(
        sys.ioctl(-1, 0, &mut [0; 88]).unwrap_err().raw_os_error(),
        Some(libc::EINVAL)
    );
}

#[test]
fn failed_stop_retains_borrowed_fd_until_sensor_cleanup_finishes() {
    let f = Fake::default();
    let mut d = ready(&f);
    f.0.lock().unwrap().errors.insert(sys::STREAMOFF, libc::EIO);
    assert_eq!(d.stop().unwrap_err().errno, libc::EIO);
    assert_eq!(d.release_buffers().unwrap_err().errno, libc::EIO);
    assert_eq!(d.borrow_fd().unwrap(), 7);
    assert_eq!(d.buffers(), 2);
    assert!(!f
        .0
        .lock()
        .unwrap()
        .events
        .iter()
        .any(|event| event == "close" || event.starts_with("unmap:")));
    assert_eq!(d.close().unwrap_err().errno, libc::EIO);
    d.close().unwrap();
    let events = &f.0.lock().unwrap().events;
    assert_eq!(
        events
            .iter()
            .filter(|event| **event == format!("ioctl:{:x}", sys::STREAMOFF))
            .count(),
        1
    );
    assert!(
        events.iter().position(|event| event == "close")
            < events.iter().position(|event| event.starts_with("unmap:"))
    );
}

#[test]
fn readonly_probe_uses_only_identity_caps_and_try_format_then_closes_once() {
    for case in 0..8 {
        let f = Fake::default();
        let expected = match case {
            0 => Ok(Some(true)),
            1 => {
                f.0.lock().unwrap().cap = 0x00800000;
                Ok(Some(false))
            }
            2 => {
                f.0.lock().unwrap().probe_width = 640;
                Ok(Some(false))
            }
            3 => {
                f.0.lock().unwrap().field = 2;
                Ok(Some(false))
            }
            4 => {
                f.0.lock()
                    .unwrap()
                    .errors
                    .insert(sys::TRY_FMT, libc::ENOTTY);
                Ok(None)
            }
            5 => {
                f.0.lock()
                    .unwrap()
                    .errors
                    .insert(sys::TRY_FMT, libc::EINVAL);
                Ok(Some(false))
            }
            6 => {
                f.0.lock().unwrap().errors.insert(sys::TRY_FMT, libc::EIO);
                Err(libc::EIO)
            }
            _ => {
                f.0.lock().unwrap().close_error = true;
                Err(libc::EINTR)
            }
        };
        assert_eq!(
            Device::probe(f.clone(), &candidate()).map_err(|e| e.errno),
            expected
        );
        let g = f.0.lock().unwrap();
        let mut expected = vec![
            "open-readonly".to_string(),
            format!("ioctl:{:x}", sys::QUERYCAP),
        ];
        if case != 1 {
            expected.push(format!("ioctl:{:x}", sys::TRY_FMT));
        }
        expected.push("close".into());
        assert_eq!(g.events, expected);
        assert_eq!(g.maps, 0);
        assert!(g.uvc_calls.is_empty());
    }
}
#[test]
fn readonly_probe_rejects_stale_identity_before_any_ioctl() {
    let f = Fake::default();
    let mut c = candidate();
    c.serial = Some(b"replacement".to_vec());
    assert_eq!(
        Device::probe(f.clone(), &c).unwrap_err().kind,
        Kind::Identity
    );
    assert_eq!(f.0.lock().unwrap().events, ["open-readonly", "close"]);
    let mut k = sys::System;
    assert_eq!(
        k.ioctl(-1, sys::TRY_FMT, &mut [0; 207])
            .unwrap_err()
            .raw_os_error(),
        Some(libc::EINVAL)
    );
}
