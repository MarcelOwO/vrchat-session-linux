use super::*;
use std::{
    collections::{HashMap, VecDeque},
    ffi::{c_void, CStr},
    sync::{Arc, Mutex},
};

#[derive(Default)]
struct Reply {
    data: Vec<u8>,
    count: Option<i32>,
    errno: Option<i32>,
    advance: f64,
}
type ControlCall = (u8, u8, u16, u16, u16, u32, Vec<u8>);
struct Fake {
    now: f64,
    timestamps: VecDeque<std::result::Result<u64, i32>>,
    usb_node: bool,
    descriptor: Vec<u8>,
    topology: [u8; 24],
    open_error: Option<i32>,
    close_error: Option<i32>,
    calls: Vec<String>,
    counts: HashMap<u64, usize>,
    fail: HashMap<(u64, usize), i32>,
    retained: Vec<usize>,
    completed: VecDeque<usize>,
    controls: Vec<ControlCall>,
    control_replies: VecDeque<Reply>,
    bulk_replies: VecDeque<Reply>,
    bulk_calls: Vec<(u32, u32, u32, Vec<u8>)>,
    polls: VecDeque<std::result::Result<i16, i32>>,
    close_count: usize,
    live_at_close: usize,
}
impl Default for Fake {
    fn default() -> Self {
        let mut descriptor = vec![0; 18];
        descriptor[..2].copy_from_slice(&[18, 1]);
        descriptor[8..12].copy_from_slice(&[4, 0x21, 0x0f, 2]);
        let mut topology = [0; 24];
        topology[0] = 24;
        topology[4] = 2;
        topology[16] = 2;
        topology[17] = 3;
        topology[18] = 4;
        Self {
            now: 1.0,
            timestamps: VecDeque::new(),
            usb_node: true,
            descriptor,
            topology,
            open_error: None,
            close_error: None,
            calls: Vec::new(),
            counts: HashMap::new(),
            fail: HashMap::new(),
            retained: Vec::new(),
            completed: VecDeque::new(),
            controls: Vec::new(),
            control_replies: VecDeque::new(),
            bulk_replies: VecDeque::new(),
            bulk_calls: Vec::new(),
            polls: VecDeque::new(),
            close_count: 0,
            live_at_close: 0,
        }
    }
}
#[derive(Clone, Default)]
struct Mock(Arc<Mutex<Fake>>);
fn info() -> Vec<u8> {
    let payload=b"/hw/platformtype=VR4U2P2\n/fw/fwversion=2.41.0-942e3e4\n/fw/t2serverversion=3.4.0-ee6bcb43\n";
    let mut out = vec![0; 20];
    out.extend((payload.len() as u32).to_le_bytes());
    out.extend(payload);
    out
}
unsafe fn reply(
    target: *mut c_void,
    length: usize,
    default: Vec<u8>,
    entry: Option<Reply>,
    fake: &mut Fake,
) -> io::Result<i32> {
    let entry = entry.unwrap_or(Reply {
        data: default,
        ..Default::default()
    });
    fake.now += entry.advance;
    if let Some(e) = entry.errno {
        return Err(io::Error::from_raw_os_error(e));
    }
    let size = entry.data.len().min(length);
    if size > 0 {
        std::ptr::copy_nonoverlapping(entry.data.as_ptr(), target.cast(), size);
    }
    Ok(entry.count.unwrap_or(entry.data.len() as i32))
}
// SAFETY: the fixture retains only SUBMIT allocations; completions stop writing
// before REAP, and close examines then retires every allocation synchronously.
// It is single-threaded through a mutex and never shares dereferenced pointers.
unsafe impl Kernel for Mock {
    fn open(&mut self, path: &CStr) -> io::Result<i32> {
        let mut s = self.0.lock().unwrap();
        s.calls.push(format!("open:{}", path.to_str().unwrap()));
        if let Some(e) = s.open_error {
            return Err(io::Error::from_raw_os_error(e));
        }
        Ok(17)
    }
    fn usb_node(&mut self, _fd: i32) -> io::Result<bool> {
        let mut s = self.0.lock().unwrap();
        s.calls.push("stat".into());
        Ok(s.usb_node)
    }
    fn descriptor(&mut self, _fd: i32) -> io::Result<Vec<u8>> {
        let mut s = self.0.lock().unwrap();
        s.calls.push("descriptor".into());
        Ok(s.descriptor.clone())
    }
    unsafe fn ioctl(&mut self, _fd: i32, command: u64, argument: *mut c_void) -> io::Result<i32> {
        let mut s = self.0.lock().unwrap();
        let n = s.counts.entry(command).or_default();
        *n += 1;
        let n = *n;
        s.calls.push(format!("ioctl:{command:x}"));
        if let Some(e) = s.fail.get(&(command, n)) {
            return Err(io::Error::from_raw_os_error(*e));
        }
        match command {
            abi::CLAIM | abi::RELEASE => {
                assert_eq!(*argument.cast::<u32>(), 0);
                Ok(0)
            }
            abi::CONNECTION => {
                std::ptr::copy_nonoverlapping(s.topology.as_ptr(), argument.cast(), 24);
                Ok(0)
            }
            abi::CONTROL => {
                let c = &*argument.cast::<abi::Control>();
                let output = if c.typ & 0x80 == 0 && c.length > 0 {
                    std::slice::from_raw_parts(c.data.cast::<u8>(), c.length as usize).to_vec()
                } else {
                    Vec::new()
                };
                s.controls.push((
                    c.typ,
                    c.request,
                    c.value,
                    c.index,
                    c.length,
                    c.timeout,
                    output.clone(),
                ));
                let default = match (c.typ, c.request) {
                    (0xc1, 0x30) => info(),
                    (0xc1, 0x46) => 1234567u64.to_le_bytes().to_vec(),
                    (0xc1, 0x45) => {
                        let mut v = vec![0; 22];
                        v[12..16].copy_from_slice(&3u32.to_le_bytes());
                        v[16..20].copy_from_slice(&42u32.to_le_bytes());
                        v
                    }
                    _ => output,
                };
                let next = s.control_replies.pop_front();
                reply(c.data, c.length as usize, default, next, &mut s)
            }
            abi::BULK => {
                let c = &*argument.cast::<abi::Bulk>();
                let data = if c.endpoint == 0x05 {
                    std::slice::from_raw_parts(c.data.cast::<u8>(), c.length as usize).to_vec()
                } else {
                    Vec::new()
                };
                s.bulk_calls
                    .push((c.endpoint, c.length, c.timeout, data.clone()));
                let next = s.bulk_replies.pop_front();
                reply(c.data, c.length as usize, data, next, &mut s)
            }
            abi::SUBMIT => {
                let u = &*argument.cast::<abi::Urb>();
                assert_eq!((u.typ, u.endpoint, u.buffer_length), (3, 0x83, 16384));
                assert!(!s.retained.contains(&(argument as usize)));
                s.retained.push(argument as usize);
                Ok(0)
            }
            abi::REAP => {
                let Some(p) = s.completed.pop_front() else {
                    return Err(io::Error::from_raw_os_error(libc::EAGAIN));
                };
                s.retained.retain(|v| *v != p);
                *argument.cast::<*mut c_void>() = p as *mut c_void;
                Ok(0)
            }
            abi::DISCARD => {
                let p = argument as usize;
                if s.completed.contains(&p) {
                    return Err(io::Error::from_raw_os_error(libc::EINVAL));
                }
                assert!(s.retained.contains(&p));
                (*argument.cast::<abi::Urb>()).status = -libc::ENOENT;
                s.completed.push_back(p);
                Ok(0)
            }
            _ => panic!("unexpected ioctl {command:x}"),
        }
    }
    fn poll(&mut self, _fd: i32, _timeout: u32) -> io::Result<i16> {
        let mut s = self.0.lock().unwrap();
        s.now += 0.001;
        let result = s.polls.pop_front().unwrap_or(Ok(if s.completed.is_empty() {
            0
        } else {
            libc::POLLOUT
        }));
        result.map_err(io::Error::from_raw_os_error)
    }
    fn now(&self) -> io::Result<f64> {
        Ok(self.0.lock().unwrap().now)
    }
    fn now_us(&self) -> io::Result<u64> {
        let mut s = self.0.lock().unwrap();
        s.calls.push("now_us".into());
        s.timestamps
            .pop_front()
            .expect("unexpected host timestamp")
            .map_err(io::Error::from_raw_os_error)
    }
    fn close(&mut self, _fd: i32) -> io::Result<()> {
        let mut s = self.0.lock().unwrap();
        s.calls.push("close".into());
        s.close_count += 1;
        s.live_at_close += s.retained.len();
        for p in &s.retained {
            unsafe {
                let u = &mut *(*p as *mut abi::Urb);
                *u.buffer.cast::<u8>() = 0;
            }
        }
        s.retained.clear();
        s.completed.clear();
        s.close_error
            .map_or(Ok(()), |e| Err(io::Error::from_raw_os_error(e)))
    }
}
fn open(m: &Mock, profile: Profile) -> Device<Mock> {
    Device::open(m.clone(), "/dev/bus/usb/001/002", profile, Some("2-3.4")).unwrap()
}
fn complete(m: &Mock, index: usize, bytes: &[u8], status: i32, actual: Option<i32>) {
    let mut s = m.0.lock().unwrap();
    let p = s.retained[index];
    assert!(!s.completed.contains(&p));
    unsafe {
        let u = &mut *(p as *mut abi::Urb);
        std::ptr::copy_nonoverlapping(bytes.as_ptr(), u.buffer.cast(), bytes.len());
        u.status = status;
        u.actual_length = actual.unwrap_or(bytes.len() as i32);
    }
    s.completed.push_back(p);
}
#[test]
fn acquisition_validates_before_claim_and_closes_once() {
    for invalid in 0..6 {
        let m = Mock::default();
        {
            let mut s = m.0.lock().unwrap();
            match invalid {
                0 => s.usb_node = false,
                1 => s.descriptor[8] = 0,
                2 => s.descriptor.pop().map(|_| ()).unwrap(),
                3 => s.topology[17] = 9,
                5 => s.topology[16] = 0,
                _ => {
                    s.fail.insert((abi::CLAIM, 1), libc::EBUSY);
                }
            }
        }
        let error = Device::open(
            m.clone(),
            "/dev/bus/usb/001/002",
            Profile::Platform,
            Some("2-3.4"),
        )
        .err()
        .unwrap();
        assert_eq!(
            error.kind,
            if invalid == 4 {
                Kind::Io
            } else {
                Kind::Invalid
            }
        );
        let s = m.0.lock().unwrap();
        assert_eq!(s.close_count, 1);
        assert_eq!(
            s.counts.get(&abi::CLAIM).copied().unwrap_or(0),
            usize::from(invalid == 4)
        );
        assert!(!s.counts.contains_key(&abi::RELEASE));
    }
    for node in [
        "/dev/null",
        "/dev/bus/usb/1/002",
        "/dev/bus/usb/001/002/",
        "/dev/bus/usb/001/é2",
    ] {
        let m = Mock::default();
        assert!(Device::open(m.clone(), node, Profile::Platform, None).is_err());
        assert!(m.0.lock().unwrap().calls.is_empty());
    }
}
#[test]
fn open_error_categories_and_release_failure() {
    for (errno, kind) in [
        (libc::ENOENT, Kind::NodeMissing),
        (libc::EACCES, Kind::Permission),
        (libc::EPERM, Kind::Permission),
        (libc::ENODEV, Kind::Disconnected),
        (libc::EIO, Kind::Io),
    ] {
        let m = Mock::default();
        m.0.lock().unwrap().open_error = Some(errno);
        let e = Device::open(m.clone(), "/dev/bus/usb/001/002", Profile::Platform, None)
            .err()
            .unwrap();
        assert_eq!((e.kind, e.errno), (kind, errno));
        assert_eq!(m.0.lock().unwrap().close_count, 0);
    }
    let m = Mock::default();
    let mut d = open(&m, Profile::Platform);
    d.channel(0, true, 2.0).unwrap();
    {
        let mut s = m.0.lock().unwrap();
        s.fail.insert((abi::RELEASE, 1), libc::ENODEV);
        s.close_error = Some(libc::EINTR);
    }
    d.close();
    d.close();
    drop(d);
    let s = m.0.lock().unwrap();
    assert_eq!((s.close_count, s.live_at_close), (1, 4));
}
#[test]
fn exact_metadata_and_clock_transfers() {
    let m = Mock::default();
    let mut d = open(&m, Profile::Platform);
    assert_eq!(d.query_info(2.0).unwrap(), info());
    assert_eq!(d.startup_status()[0], 2);
    assert_eq!(d.query_info(2.0).unwrap_err().kind, Kind::State);
    assert_eq!(d.probe_clock(2.0).unwrap(), 3);
    assert_eq!(d.clock_ctrl1(2.0).unwrap(), 1234567);
    assert_eq!(d.clock_legacy(2.0).unwrap(), 3000042);
    let s = m.0.lock().unwrap();
    let c = &s.controls;
    assert_eq!(
        c[0],
        (0x41, 0x30, 0, 0, 24, 1000, usb::info_request().to_vec())
    );
    assert_eq!(c[1].0, 0xc1);
    assert_eq!(c[1].4, 512);
    assert_eq!((c[2].0, c[2].1, c[2].2, c[2].4), (0xc1, 0x46, 1, 8));
    assert_eq!(
        c[4],
        (
            0x41,
            0x45,
            1,
            0,
            22,
            1000,
            time_sync::legacy_request().to_vec()
        )
    );
    assert_eq!((c[5].0, c[5].1, c[5].4), (0xc1, 0x45, 22));
}
#[test]
fn unknown_metadata_out_is_never_retried() {
    for failure in [
        Reply {
            errno: Some(libc::ENODEV),
            ..Default::default()
        },
        Reply {
            count: Some(23),
            ..Default::default()
        },
        Reply {
            count: Some(25),
            ..Default::default()
        },
    ] {
        let m = Mock::default();
        let mut d = open(&m, Profile::Platform);
        let expected = if failure.errno.is_some() {
            Kind::Io
        } else {
            Kind::PartialWrite
        };
        m.0.lock().unwrap().control_replies.push_back(failure);
        assert_eq!(d.query_info(2.0).unwrap_err().kind, expected);
        assert_eq!(d.startup_status()[0], 1);
        assert_eq!(d.query_info(2.0).unwrap_err().kind, Kind::State);
        assert_eq!(m.0.lock().unwrap().controls.len(), 1);
    }
    let m = Mock::default();
    let mut d = open(&m, Profile::Platform);
    assert_eq!(d.query_info(1.0).unwrap_err().kind, Kind::Deadline);
    assert_eq!(d.startup_status()[0], 0);
    m.0.lock()
        .unwrap()
        .fail
        .insert((abi::CONTROL, 2), libc::ENODEV);
    assert_eq!(d.query_info(2.0).unwrap_err().kind, Kind::Disconnected);
    assert_eq!(d.startup_status()[0], 1);
}
#[test]
fn clock_probe_only_falls_back_for_unsupported() {
    for errno in [
        libc::EPIPE,
        libc::EOPNOTSUPP,
        libc::ENOSYS,
        libc::ENODEV,
        libc::EINTR,
        libc::ETIMEDOUT,
    ] {
        let m = Mock::default();
        let mut d = open(&m, Profile::Revision);
        m.0.lock().unwrap().fail.insert((abi::CONTROL, 1), errno);
        let result = d.probe_clock(2.0);
        if [libc::EPIPE, libc::EOPNOTSUPP, libc::ENOSYS].contains(&errno) {
            assert_eq!(result, Ok(2));
        } else {
            assert!(result.is_err());
        }
        assert_eq!(d.probe_clock(2.0).unwrap_err().kind, Kind::State);
        assert_eq!(m.0.lock().unwrap().controls.len(), 0);
    }
    let m = Mock::default();
    let mut d = open(&m, Profile::Revision);
    assert_eq!(d.probe_clock(1.0).unwrap_err().kind, Kind::Deadline);
    assert_eq!(d.startup_status()[1], 1);
}
#[test]
fn legacy_deadline_distinguishes_unsent_and_sent() {
    let m = Mock::default();
    let mut d = open(&m, Profile::Revision);
    assert_eq!(
        d.clock_legacy(1.0).unwrap_err().kind,
        Kind::LegacyNotSubmitted
    );
    assert!(m.0.lock().unwrap().controls.is_empty());
    m.0.lock().unwrap().control_replies.push_back(Reply {
        count: Some(22),
        advance: 2.0,
        ..Default::default()
    });
    assert_eq!(d.clock_legacy(2.0), Err(Error::io_code(libc::ETIMEDOUT)));
    assert_eq!(m.0.lock().unwrap().controls.len(), 1);
}
#[test]
fn synchronous_reads_retry_only_interruption_and_preserve_deadline() {
    let m = Mock::default();
    let mut d = open(&m, Profile::Revision);
    {
        let mut s = m.0.lock().unwrap();
        s.bulk_replies.push_back(Reply {
            errno: Some(libc::EINTR),
            advance: 0.5,
            ..Default::default()
        });
        s.bulk_replies.push_back(Reply {
            data: b"hello".to_vec(),
            ..Default::default()
        });
    }
    assert_eq!(d.read(2.0, Some(10)).unwrap(), Some(b"hello".to_vec()));
    {
        let s = m.0.lock().unwrap();
        assert_eq!(s.bulk_calls[0].2, 1000);
        assert_eq!(s.bulk_calls[1].2, 500);
    }
    for errno in [libc::EAGAIN, libc::ETIMEDOUT] {
        m.0.lock().unwrap().bulk_replies.push_back(Reply {
            errno: Some(errno),
            ..Default::default()
        });
        assert_eq!(d.read(2.0, None), Ok(None));
    }
    assert_eq!(d.read(1.0, None), Ok(None));
    m.0.lock().unwrap().bulk_replies.push_back(Reply {
        errno: Some(libc::ENODEV),
        ..Default::default()
    });
    assert_eq!(d.read(2.0, None).unwrap_err().kind, Kind::Disconnected);
}
#[test]
fn writes_never_retry_uncertain_or_short_delivery() {
    for reply in [
        Reply {
            errno: Some(libc::EINTR),
            ..Default::default()
        },
        Reply {
            errno: Some(libc::ENODEV),
            ..Default::default()
        },
        Reply {
            count: Some(2),
            ..Default::default()
        },
        Reply {
            count: Some(4),
            ..Default::default()
        },
    ] {
        let m = Mock::default();
        let mut d = open(&m, Profile::Revision);
        let expected = if reply.errno.is_some() {
            Kind::Io
        } else {
            Kind::PartialWrite
        };
        m.0.lock().unwrap().bulk_replies.push_back(reply);
        assert_eq!(d.write(b"abc", 2.0).unwrap_err().kind, expected);
        assert_eq!(m.0.lock().unwrap().bulk_calls.len(), 1);
    }
    let m = Mock::default();
    let mut d = open(&m, Profile::Revision);
    assert_eq!(d.write(b"abc", 2.0), Ok(3));
    assert_eq!(m.0.lock().unwrap().bulk_calls[0].0, 0x05);
}
#[test]
fn queue_primes_before_channel_and_restores_submission_order() {
    let m = Mock::default();
    let mut d = open(&m, Profile::Platform);
    d.channel(0, true, 2.0).unwrap();
    {
        let s = m.0.lock().unwrap();
        let submit = format!("ioctl:{:x}", abi::SUBMIT);
        let control = format!("ioctl:{:x}", abi::CONTROL);
        let first = s.calls.iter().position(|x| x == &submit).unwrap();
        assert_eq!(
            &s.calls[first..first + 4],
            &[submit.clone(), submit.clone(), submit.clone(), submit]
        );
        assert_eq!(s.calls[first + 4], control);
    }
    complete(&m, 1, b"second", 0, None);
    complete(&m, 0, b"first", 0, None);
    assert_eq!(d.read(2.0, Some(2)).unwrap(), Some(b"fi".to_vec()));
    let before = m.0.lock().unwrap().counts.clone();
    assert_eq!(d.read(1.0, Some(2)), Ok(None));
    assert_eq!(m.0.lock().unwrap().counts, before);
    assert_eq!(d.read(2.0, None).unwrap(), Some(b"rst".to_vec()));
    assert_eq!(d.read(2.0, None).unwrap(), Some(b"second".to_vec()));
    assert_eq!(
        d.queue_status(),
        Some(Stats {
            transfers: 2,
            bytes: 11,
            timeouts: 0
        })
    );
    assert_eq!(d.read(2.0, None), Ok(None));
    assert_eq!(d.queue_status().unwrap().timeouts, 1);
}
#[test]
fn queue_zero_completion_and_last_channel_cleanup() {
    let m = Mock::default();
    let mut d = open(&m, Profile::Platform);
    d.channel(0, true, 2.0).unwrap();
    d.channel(1, true, 2.0).unwrap();
    complete(&m, 0, b"", 0, None);
    assert_eq!(d.read(2.0, None), Ok(Some(Vec::new())));
    d.channel(0, false, 2.0).unwrap();
    assert_eq!(m.0.lock().unwrap().retained.len(), 4);
    d.channel(1, false, 2.0).unwrap();
    assert!(d.queue_status().is_none());
    assert!(m.0.lock().unwrap().retained.is_empty());
    assert!(d.is_open());
    d.channel(0, true, 2.0).unwrap();
    assert_eq!(d.queue_status(), Some(Stats::default()));
    drop(d);
    assert_eq!(m.0.lock().unwrap().live_at_close, 4);
}
#[test]
fn partial_prime_and_channel_control_failure_close_before_free() {
    for nth in 1..=5 {
        let m = Mock::default();
        let mut d = open(&m, Profile::Platform);
        m.0.lock().unwrap().fail.insert(
            (
                if nth < 5 { abi::SUBMIT } else { abi::CONTROL },
                if nth < 5 { nth } else { 1 },
            ),
            libc::EIO,
        );
        assert_eq!(d.channel(0, true, 2.0).unwrap_err().kind, Kind::Io);
        assert!(!d.is_open());
        let s = m.0.lock().unwrap();
        assert_eq!(s.close_count, 1);
        assert_eq!(s.live_at_close, nth - 1);
        assert!(s.controls.is_empty());
    }
}
#[test]
fn queue_terminal_failures_retire_all_storage() {
    for scenario in 0..7 {
        let m = Mock::default();
        let mut d = open(&m, Profile::Platform);
        d.channel(0, true, 2.0).unwrap();
        match scenario {
            0 => complete(&m, 0, b"", -libc::EIO, None),
            1 => complete(&m, 0, b"", 0, Some(16385)),
            2 => complete(&m, 0, b"", 0, Some(-1)),
            3 => {
                complete(&m, 0, b"a", 0, None);
                m.0.lock().unwrap().fail.insert((abi::SUBMIT, 5), libc::EIO);
            }
            4 => {
                m.0.lock().unwrap().completed.push_back(1);
            }
            5 => {
                m.0.lock().unwrap().polls.push_back(Ok(libc::POLLHUP));
            }
            _ => {
                complete(&m, 0, b"", 0, None);
                m.0.lock().unwrap().fail.insert((abi::REAP, 1), libc::EIO);
            }
        }
        assert!(d.read(2.0, None).is_err());
        assert!(!d.is_open());
        let s = m.0.lock().unwrap();
        assert_eq!(s.close_count, 1);
        assert!(s.retained.is_empty());
        assert!(s.live_at_close >= 3);
    }
}
#[test]
fn cleanup_failures_close_fd_with_unreaped_transfers() {
    for scenario in 0..3 {
        let m = Mock::default();
        let mut d = open(&m, Profile::Platform);
        d.channel(0, true, 2.0).unwrap();
        {
            let mut s = m.0.lock().unwrap();
            if scenario == 0 {
                s.fail.insert((abi::DISCARD, 2), libc::EIO);
            } else if scenario == 1 {
                s.fail.insert((abi::REAP, 2), libc::EIO);
            } else {
                s.control_replies.push_back(Reply {
                    count: Some(0),
                    advance: 2.0,
                    ..Default::default()
                });
            }
        }
        assert!(d.channel(0, false, 2.0).is_err());
        assert!(!d.is_open());
        let s = m.0.lock().unwrap();
        assert_eq!(s.close_count, 1);
        assert!(s.live_at_close >= 3);
    }
}
#[test]
fn queue_interruption_and_again_leave_deadline_bounded() {
    let m = Mock::default();
    let mut d = open(&m, Profile::Platform);
    d.channel(0, true, 2.0).unwrap();
    complete(&m, 0, b"a", 0, None);
    {
        let mut s = m.0.lock().unwrap();
        s.polls.push_back(Err(libc::EINTR));
        s.fail.insert((abi::REAP, 1), libc::EAGAIN);
    }
    assert_eq!(d.read(2.0, None), Ok(Some(b"a".to_vec())));
    assert!(d.is_open());
    {
        let mut s = m.0.lock().unwrap();
        s.polls.push_back(Err(libc::EINTR));
    }
    let deadline = m.0.lock().unwrap().now + 0.0005;
    assert_eq!(d.read(deadline, None), Ok(None));
    assert!(d.is_open());
    assert_eq!(m.0.lock().unwrap().retained.len(), 4);
}
#[test]
fn uncertain_revision_channel_is_not_reused() {
    let m = Mock::default();
    let mut d = open(&m, Profile::Revision);
    m.0.lock()
        .unwrap()
        .fail
        .insert((abi::CONTROL, 1), libc::EINTR);
    assert!(d.channel(0, true, 2.0).is_err());
    assert!(d.is_open());
    assert_eq!(d.next_unused_channel(), Ok(1));
    assert_eq!(d.channel(0, true, 2.0).unwrap_err().kind, Kind::State);
    assert_eq!(d.startup_status(), [0, 0, 0, 1]);
}
#[test]
fn malformed_bounds_do_not_submit() {
    let m = Mock::default();
    let mut d = open(&m, Profile::Platform);
    for deadline in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        assert_eq!(d.read(deadline, None).unwrap_err().kind, Kind::Invalid);
    }
    for bound in [0, 1024 * 1024 + 1] {
        assert_eq!(d.read(2.0, Some(bound)).unwrap_err().kind, Kind::Invalid);
    }
    assert_eq!(d.channel(12, true, 2.0).unwrap_err().kind, Kind::Invalid);
    assert_eq!(d.write(b"", 2.0).unwrap_err().kind, Kind::Invalid);
    assert!(m.0.lock().unwrap().controls.is_empty());
    assert!(m.0.lock().unwrap().bulk_calls.is_empty());
}

// Timestamps are injected independently of the float deadline clock. In
// particular these two host values cannot both round-trip through binary64.
#[test]
fn clock_samples_bracket_ctrl1_and_both_legacy_transfers() {
    let tick = (1u64 << 53) + 1;
    for (method, time, transfers) in [
        (ClockMethod::Ctrl1, 1234567, 1),
        (ClockMethod::Legacy, 3000042, 2),
    ] {
        let m = Mock::default();
        let mut d = open(&m, Profile::Revision);
        {
            let mut s = m.0.lock().unwrap();
            s.timestamps.extend([Ok(tick), Ok(tick + 187)]);
            s.calls.clear();
        }
        let sample = d.clock_sample(method, 2.).unwrap();
        assert_eq!(
            sample,
            time_sync::Sample {
                before: tick,
                after: tick + 187,
                device: time
            }
        );
        let s = m.0.lock().unwrap();
        let mut expected = vec![String::from("now_us")];
        expected.extend(std::iter::repeat_n(
            format!("ioctl:{:x}", abi::CONTROL),
            transfers,
        ));
        expected.push(String::from("now_us"));
        assert_eq!(s.calls, expected);
    }
}

#[test]
fn sampling_preserves_transfer_failures_and_never_retries() {
    for (method, deadline, reply, error, transfers) in [
        (
            ClockMethod::Ctrl1,
            1.,
            Reply::default(),
            Error::new(Kind::Deadline),
            0,
        ),
        (
            ClockMethod::Legacy,
            1.,
            Reply::default(),
            Error::new(Kind::LegacyNotSubmitted),
            0,
        ),
        (
            ClockMethod::Ctrl1,
            2.,
            Reply {
                errno: Some(libc::ETIMEDOUT),
                ..Default::default()
            },
            Error::io_code(libc::ETIMEDOUT),
            1,
        ),
        (
            ClockMethod::Legacy,
            2.,
            Reply {
                count: Some(22),
                advance: 2.,
                ..Default::default()
            },
            Error::io_code(libc::ETIMEDOUT),
            1,
        ),
        (
            ClockMethod::Legacy,
            2.,
            Reply {
                count: Some(21),
                ..Default::default()
            },
            Error::partial(),
            1,
        ),
    ] {
        let m = Mock::default();
        let mut d = open(&m, Profile::Revision);
        {
            let mut s = m.0.lock().unwrap();
            s.timestamps.push_back(Ok(123));
            s.control_replies.push_back(reply);
        }
        assert_eq!(d.clock_sample(method, deadline), Err(error));
        assert_eq!(m.0.lock().unwrap().controls.len(), transfers);
    }
}

#[test]
fn failed_host_timestamp_discards_sample_without_repeating_device_io() {
    for transfers in [0, 1] {
        let m = Mock::default();
        let mut d = open(&m, Profile::Platform);
        {
            let mut s = m.0.lock().unwrap();
            if transfers == 1 {
                s.timestamps.push_back(Ok(12));
            }
            s.timestamps.push_back(Err(libc::EOVERFLOW));
        }
        assert_eq!(
            d.clock_sample(ClockMethod::Ctrl1, 2.),
            Err(Error::io_code(libc::EOVERFLOW))
        );
        assert_eq!(m.0.lock().unwrap().controls.len(), transfers);
        d.close();
        assert_eq!(
            d.clock_sample(ClockMethod::Ctrl1, 2.),
            Err(Error::new(Kind::State))
        );
    }
}
