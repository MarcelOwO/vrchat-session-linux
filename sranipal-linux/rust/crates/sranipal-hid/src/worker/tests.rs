use super::*;
use std::collections::VecDeque;
#[derive(Default)]
struct Data {
    now: f64,
    advance_on_send: f64,
    reads: VecDeque<Result<Option<Vec<u8>>>>,
    read_calls: usize,
    returned_reports: usize,
    processed_reports: usize,
    deadlines: Vec<f64>,
    attempts: usize,
    sent: Vec<Vec<u8>>,
    send_error: Option<Error>,
    close_error: Option<Error>,
    closes: usize,
    block_send: bool,
    entered: bool,
    released: bool,
    panic_read: bool,
    panic_close: bool,
}
#[derive(Default)]
struct Harness {
    data: Mutex<Data>,
    changed: Condvar,
}
#[derive(Clone, Default)]
struct Fake(Arc<Harness>);
impl Fake {
    fn update(&self, f: impl FnOnce(&mut Data)) {
        let mut d = self.0.data.lock().unwrap();
        f(&mut d);
        self.0.changed.notify_all();
    }
    fn wait(&self, f: impl Fn(&Data) -> bool) {
        let deadline = Instant::now() + Duration::from_secs(2);
        let mut d = self.0.data.lock().unwrap();
        while !f(&d) {
            let left = deadline.saturating_duration_since(Instant::now());
            assert!(!left.is_zero(), "fake transport condition timed out");
            d = self.0.changed.wait_timeout(d, left).unwrap().0;
        }
    }
    fn queue(&self, report: Vec<u8>) {
        self.update(|d| d.reads.push_back(Ok(Some(report))));
    }
}
impl Transport for Fake {
    fn now(&mut self) -> Result<f64> {
        Ok(self.0.data.lock().unwrap().now)
    }
    fn read(&mut self, deadline: f64) -> Result<Option<Vec<u8>>> {
        let mut d = self.0.data.lock().unwrap();
        d.read_calls += 1;
        d.processed_reports = d.returned_reports;
        d.deadlines.push(deadline);
        self.0.changed.notify_all();
        if d.panic_read {
            d.panic_read = false;
            drop(d);
            panic!("synthetic read panic");
        }
        if d.reads.is_empty() {
            d = self
                .0
                .changed
                .wait_timeout(d, Duration::from_millis(5))
                .unwrap()
                .0;
        }
        let result = d.reads.pop_front().unwrap_or(Ok(None));
        if matches!(result, Ok(Some(_))) {
            d.returned_reports += 1;
        }
        result
    }
    fn send(&mut self, report: &[u8]) -> Result<()> {
        let mut d = self.0.data.lock().unwrap();
        d.attempts += 1;
        if d.block_send {
            d.entered = true;
            self.0.changed.notify_all();
            let end = Instant::now() + Duration::from_secs(2);
            while !d.released {
                let left = end.saturating_duration_since(Instant::now());
                assert!(!left.is_zero(), "blocked feature not released by test");
                d = self.0.changed.wait_timeout(d, left).unwrap().0;
            }
            assert_eq!(d.closes, 0);
            d.block_send = false;
        }
        if let Some(error) = d.send_error {
            return Err(error);
        }
        d.sent.push(report.to_vec());
        d.now += d.advance_on_send;
        self.0.changed.notify_all();
        Ok(())
    }
    fn close(&mut self) -> Result<()> {
        let mut d = self.0.data.lock().unwrap();
        d.closes += 1;
        self.0.changed.notify_all();
        if d.panic_close {
            drop(d);
            panic!("synthetic cleanup panic");
        }
        d.close_error.map_or(Ok(()), Err)
    }
}
fn status(code: u8) -> Vec<u8> {
    let mut r = vec![0; 64];
    r[..3].copy_from_slice(&[3, 0xd0, 0x2c]);
    r[61] = code;
    r[62..].copy_from_slice(&[0x12, 0x34]);
    r
}
fn worker(fake: &Fake, request: bool, own: bool) -> Worker<Fake> {
    Worker::new(fake.clone(), b"unit-A", request, own).unwrap()
}
fn settle(w: &Worker<Fake>) {
    w.shared.wait(Duration::from_secs(1), false).unwrap();
}
fn count(w: &Worker<Fake>, f: impl Fn(&Snapshot) -> bool) {
    let end = Instant::now() + Duration::from_secs(1);
    let mut s = w.shared.snapshot.lock().unwrap();
    while !f(&s) {
        let left = end.saturating_duration_since(Instant::now());
        assert!(!left.is_zero(), "worker counter timed out");
        s = w.shared.changed.wait_timeout(s, left).unwrap().0;
    }
}
#[test]
fn explicit_start_readiness_counters_and_rate_after_send_completion() {
    let f = Fake::default();
    let w = worker(&f, true, true);
    assert_eq!(w.snapshot().state, State::New);
    assert!(f.0.data.lock().unwrap().sent.is_empty());
    assert_eq!(w.wait_ready(Duration::ZERO).unwrap_err().kind, Kind::State);
    w.start().unwrap();
    w.wait_ready(Duration::from_secs(1)).unwrap();
    assert_eq!(w.start().unwrap_err().kind, Kind::State);
    assert_eq!(
        f.0.data.lock().unwrap().sent,
        vec![hid::status_request().to_vec()]
    );
    f.queue(vec![1, 2]);
    count(&w, |s| s.ignored == 1);
    f.update(|d| d.advance_on_send = 0.2);
    f.queue(status(1));
    count(&w, |s| s.responses == 1);
    f.wait(|d| d.processed_reports == 2);
    f.update(|d| d.now = 0.69);
    f.queue(status(2));
    count(&w, |s| s.valid == 2);
    f.wait(|d| d.processed_reports == 3);
    assert_eq!(w.snapshot().responses, 1);
    f.update(|d| d.now = 0.7);
    f.queue(status(1));
    count(&w, |s| s.responses == 2);
    w.stop(Duration::from_secs(1)).unwrap();
    w.stop(Duration::ZERO).unwrap();
    let s = w.snapshot();
    assert_eq!((s.valid, s.ignored, s.requests, s.responses), (3, 1, 1, 2));
    assert_eq!((s.codes[1], s.codes[2]), (2, 1));
    assert_eq!(s.state, State::Stopped);
    assert!(s.done && s.joined && s.stop_requested);
    assert_eq!(w.wait_ready(Duration::ZERO).unwrap_err().kind, Kind::State);
    let d = f.0.data.lock().unwrap();
    assert_eq!(d.closes, 1);
    assert_eq!(d.sent[1], hid::keepalive(b"unit-A", &status(1)).unwrap());
    assert_eq!(d.deadlines[0], 0.1);
}
#[test]
fn blocked_initial_request_keeps_owner_until_return() {
    for own in [false, true] {
        let f = Fake::default();
        f.update(|d| d.block_send = true);
        let w = worker(&f, true, own);
        w.start().unwrap();
        f.wait(|d| d.entered);
        assert_eq!(
            w.wait_ready(Duration::from_millis(1)).unwrap_err().kind,
            Kind::Timeout
        );
        assert_eq!(
            w.stop(Duration::from_millis(1)).unwrap_err().kind,
            Kind::Timeout
        );
        assert!(!w.snapshot().ready);
        assert!(!w.snapshot().done);
        assert_eq!(w.snapshot().requests, 0);
        assert_eq!(f.0.data.lock().unwrap().closes, 0);
        f.update(|d| d.released = true);
        w.stop(Duration::from_secs(1)).unwrap();
        let d = f.0.data.lock().unwrap();
        assert_eq!(d.closes, usize::from(own));
        assert_eq!(d.read_calls, 0);
        assert_eq!(w.snapshot().requests, 1);
    }
}
#[test]
fn drop_requests_stop_without_closing_inflight_feature() {
    let f = Fake::default();
    f.update(|d| d.block_send = true);
    let w = worker(&f, true, true);
    w.start().unwrap();
    f.wait(|d| d.entered);
    drop(w);
    assert_eq!(f.0.data.lock().unwrap().closes, 0);
    f.update(|d| d.released = true);
    f.wait(|d| d.closes == 1);
}
#[test]
fn early_stop_and_spawn_failure_keep_exact_ownership() {
    for own in [false, true] {
        let f = Fake::default();
        let w = worker(&f, true, own);
        w.stop(Duration::ZERO).unwrap();
        assert_eq!(w.snapshot().state, State::Stopped);
        assert_eq!(w.start().unwrap_err().kind, Kind::State);
        drop(w);
        assert_eq!(f.0.data.lock().unwrap().closes, usize::from(own));
        assert!(f.0.data.lock().unwrap().sent.is_empty());
        let f = Fake::default();
        let w = worker(&f, true, own);
        assert_eq!(
            w.start_with(|_| Err(std::io::Error::from_raw_os_error(libc::EAGAIN)))
                .unwrap_err()
                .errno,
            libc::EAGAIN
        );
        assert_eq!(w.snapshot().state, State::Failed);
        assert!(!w.snapshot().started);
        assert_eq!(f.0.data.lock().unwrap().closes, 0);
        w.stop(Duration::ZERO).unwrap();
        drop(w);
        assert_eq!(f.0.data.lock().unwrap().closes, usize::from(own));
    }
}
#[test]
fn read_disconnect_and_uncertain_feature_failure_remain_distinct() {
    for (request, error) in [
        (
            false,
            Error {
                kind: Kind::Disconnected,
                errno: libc::ENODEV,
            },
        ),
        (
            true,
            Error {
                kind: Kind::Io,
                errno: libc::ENODEV,
            },
        ),
    ] {
        let f = Fake::default();
        f.update(|d| {
            d.close_error = Some(Error {
                kind: Kind::Io,
                errno: libc::EINTR,
            });
            if request {
                d.send_error = Some(error);
            } else {
                d.reads.push_back(Err(error));
            }
        });
        let w = worker(&f, request, true);
        w.start().unwrap();
        settle(&w);
        assert_eq!(w.check(), Err(error));
        assert_eq!(w.wait_ready(Duration::ZERO), Err(error));
        w.stop(Duration::from_secs(1)).unwrap();
        let d = f.0.data.lock().unwrap();
        assert_eq!(d.closes, 1);
        assert_eq!(d.attempts, usize::from(request));
        if request {
            assert_eq!(d.read_calls, 0);
        }
        assert_eq!(w.snapshot().requests, 0);
    }
}
#[test]
fn keepalive_failure_counts_status_but_never_retries() {
    let f = Fake::default();
    f.update(|d| {
        d.send_error = Some(Error {
            kind: Kind::Io,
            errno: libc::EIO,
        });
        d.reads.push_back(Ok(Some(status(7))));
    });
    let w = worker(&f, false, true);
    w.start().unwrap();
    settle(&w);
    w.stop(Duration::from_secs(1)).unwrap();
    let s = w.snapshot();
    assert_eq!((s.valid, s.codes[7], s.responses), (1, 1, 0));
    assert_eq!(s.error.unwrap().kind, Kind::Io);
    assert_eq!(f.0.data.lock().unwrap().attempts, 1);
}
#[test]
fn cleanup_failure_and_panics_always_publish_completion() {
    let f = Fake::default();
    f.update(|d| {
        d.close_error = Some(Error {
            kind: Kind::Io,
            errno: libc::EIO,
        })
    });
    let w = worker(&f, false, true);
    w.start().unwrap();
    w.wait_ready(Duration::from_secs(1)).unwrap();
    w.stop(Duration::from_secs(1)).unwrap();
    assert_eq!(w.snapshot().state, State::Failed);
    assert_eq!(w.check().unwrap_err().errno, libc::EIO);
    for panic_close in [false, true] {
        let f = Fake::default();
        f.update(|d| {
            d.panic_read = true;
            d.panic_close = panic_close;
        });
        let w = worker(&f, false, true);
        w.start().unwrap();
        settle(&w);
        w.stop(Duration::from_secs(1)).unwrap();
        assert_eq!(w.check().unwrap_err().kind, Kind::WorkerPanic);
        assert_eq!(f.0.data.lock().unwrap().closes, 1);
    }
    let f = Fake::default();
    f.update(|d| d.panic_close = true);
    let w = worker(&f, false, true);
    assert_eq!(w.stop(Duration::ZERO).unwrap_err().kind, Kind::WorkerPanic);
    assert!(w.snapshot().done);
}
#[test]
fn concurrent_stops_wake_after_one_cleanup() {
    let f = Fake::default();
    f.update(|d| d.block_send = true);
    let w = Arc::new(worker(&f, true, true));
    w.start().unwrap();
    f.wait(|d| d.entered);
    let other = w.clone();
    let pending = thread::spawn(move || other.stop(Duration::from_secs(1)));
    assert_eq!(
        w.stop(Duration::from_millis(1)).unwrap_err().kind,
        Kind::Timeout
    );
    f.update(|d| d.released = true);
    pending.join().unwrap().unwrap();
    w.stop(Duration::ZERO).unwrap();
    assert_eq!(f.0.data.lock().unwrap().closes, 1);
}
#[test]
fn invalid_serial_and_clock_never_send_a_keepalive() {
    for serial in [&b""[..], b"a\0"] {
        let f = Fake::default();
        assert!(Worker::new(f.clone(), serial, true, true).is_err());
        assert_eq!(f.0.data.lock().unwrap().attempts, 0);
    }
    let f = Fake::default();
    f.update(|d| d.now = f64::NAN);
    let w = worker(&f, false, true);
    w.start().unwrap();
    settle(&w);
    w.stop(Duration::from_secs(1)).unwrap();
    assert_eq!(w.check().unwrap_err().kind, Kind::Invalid);
    assert_eq!(f.0.data.lock().unwrap().attempts, 0);
}
