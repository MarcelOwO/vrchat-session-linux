use super::*;
use crate::{eye_events::Association, eye_stream::StreamConfig};
use sranipal_core::wire::{Message, Mode};
use std::{
    cell::Cell,
    collections::VecDeque,
    fs,
    os::unix::fs::DirBuilderExt,
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering},
};

struct Directory(PathBuf);

impl Directory {
    fn new() -> Self {
        static ID: AtomicU64 = AtomicU64::new(0);
        let unique = ID.fetch_add(1, Ordering::Relaxed);
        let path =
            std::env::temp_dir().join(format!("srl-eye-pump-{}-{unique}", std::process::id()));
        fs::DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }

    fn config(&self) -> StreamConfig {
        StreamConfig {
            mode: Mode::Service,
            association: Association::WearableOnly,
            allow_partial: false,
            arrival_limit: None,
            max_clock_age: None,
            bypass: Default::default(),
        }
    }

    fn driver(&self, method: ClockMethod) -> EyeDriver {
        let stream = EyeStream::open(self.config(), &self.0, None).unwrap();
        EyeDriver::new(stream, method, 2., 2).unwrap()
    }
}

impl Drop for Directory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[derive(Default)]
struct Host {
    queued: Option<u64>,
    waiting: bool,
    completed: Vec<Completion>,
}
impl ClockRequests for Host {
    fn take(&mut self) -> Option<u64> {
        self.queued.take()
    }
    fn is_waiting(&self, _: u64) -> bool {
        self.waiting
    }
    fn complete(&mut self, result: Completion) {
        self.completed.push(result);
    }
}

struct Fixture<'a> {
    now: &'a Cell<u64>,
    samples: VecDeque<(u64, sranipal_usb::Result<Sample>)>,
    reads: VecDeque<sranipal_usb::Result<Option<Vec<u8>>>>,
    operations: Vec<&'static str>,
}

impl<'a> Fixture<'a> {
    fn new(now: &'a Cell<u64>) -> Self {
        Self {
            now,
            samples: VecDeque::new(),
            reads: VecDeque::new(),
            operations: Vec::new(),
        }
    }
}

impl StreamTransport for Fixture<'_> {
    fn sample_clock(&mut self, _: ClockMethod, _: f64) -> sranipal_usb::Result<Sample> {
        self.operations.push("sample");
        let (advance, result) = self.samples.pop_front().expect("unexpected exchange");
        self.now.set(self.now.get() + advance);
        result
    }
    fn read_bulk(&mut self, _: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        self.operations.push("poll");
        self.reads.pop_front().expect("unexpected read")
    }
}

#[test]
fn buffered_subscription_tail_waits_for_clock_before_the_next_bulk_read() {
    let dir = Directory::new();
    let stream = EyeStream::open(dir.config(), &dir.0, None).unwrap();
    let message = |id| Message {
        words: [0x4e, id, 0, 999, 0],
        payload: Vec::new(),
    };
    let mut driver = EyeDriver::from_startup(
        stream,
        ClockMethod::Ctrl1,
        2.,
        1,
        vec![Packet {
            direction: 0,
            message: message(11),
        }],
    )
    .unwrap();
    let now = Cell::new(1_000_000_000);
    let mut clock = || Ok(now.get());
    let mut source = Fixture::new(&now);
    source.samples.push_back((
        1_000,
        Ok(Sample {
            before: 1_000_000,
            device: 42,
            after: 1_000_001,
        }),
    ));
    source
        .reads
        .push_back(Ok(Some(message(12).encode().unwrap())));
    let expired = driver
        .step(&mut source, &mut clock, now.get(), None)
        .unwrap();
    assert!(expired.controls.is_empty() && source.operations.is_empty());
    let tail = driver
        .step(&mut source, &mut clock, now.get() + 1_000, None)
        .unwrap();
    assert!(!tail.polled);
    assert_eq!(tail.clock_outcome, Some(Outcome::Accepted));
    assert_eq!(tail.controls[0].message, message(11));
    assert_eq!(source.operations, ["sample"]);
    let next = driver
        .step(&mut source, &mut clock, now.get() + 1_000, None)
        .unwrap();
    assert!(next.polled);
    assert_eq!(next.controls[0].message, message(12));
    assert_eq!(source.operations, ["sample", "poll"]);
}

#[test]
fn request_retries_leave_a_bulk_turn_and_expired_turns_leave_the_queue_untouched() {
    let dir = Directory::new();
    let mut driver = dir.driver(ClockMethod::Ctrl1);
    let now = Cell::new(1_000_000_000);
    let mut clock = || Ok(now.get());
    let mut source = Fixture::new(&now);
    let timeout = UsbError {
        kind: Kind::Io,
        errno: libc::ETIMEDOUT,
    };
    let reply = Message {
        words: [0x52, 91, 1670, 0, 0],
        payload: Vec::new(),
    };
    source
        .samples
        .extend([(10_000_000, Err(timeout)), (0, Err(timeout))]);
    source
        .reads
        .extend([Ok(Some(reply.encode().unwrap())), Ok(None)]);
    let mut host = Host {
        queued: Some(9),
        waiting: true,
        ..Default::default()
    };
    let expired = driver
        .step(&mut source, &mut clock, now.get(), Some(&mut host))
        .unwrap();
    assert!(!expired.polled && source.operations.is_empty());
    assert_eq!(host.queued, Some(9));
    let end = now.get() + 10_000_000;
    let turn = driver
        .step(&mut source, &mut clock, end, Some(&mut host))
        .unwrap();
    assert_eq!(turn.clock_outcome, Some(Outcome::NoSample));
    assert!(!turn.polled);
    assert!(host.completed.is_empty());

    let next = now.get() + 10_000_000;
    let turn = driver
        .step(&mut source, &mut clock, next, Some(&mut host))
        .unwrap();
    assert!(turn.polled && turn.clock_outcome.is_none());
    assert_eq!(turn.controls[0].message, reply);
    driver
        .step(&mut source, &mut clock, next, Some(&mut host))
        .unwrap();
    assert_eq!(source.operations, ["sample", "poll", "sample", "poll"]);
    assert_eq!(
        host.completed,
        [Completion {
            token: 9,
            status: -1
        }]
    );
    driver.finish().unwrap();
}

#[test]
fn slow_exchange_completes_but_cancelled_token_does_not_trigger_a_retry() {
    let dir = Directory::new();
    let mut driver = dir.driver(ClockMethod::Ctrl1);
    let now = Cell::new(1_000_000_000);
    let mut clock = || Ok(now.get());
    let mut source = Fixture::new(&now);
    let timeout = UsbError {
        kind: Kind::Io,
        errno: libc::ETIMEDOUT,
    };
    source.samples.extend([
        (0, Err(timeout)),
        (
            0,
            Ok(Sample {
                before: 1,
                after: 7001,
                device: 1,
            }),
        ),
    ]);
    source.reads.extend([Ok(None), Ok(None), Ok(None)]);
    let mut host = Host {
        queued: Some(42),
        waiting: true,
        ..Default::default()
    };
    let end = now.get() + 20_000_000;
    driver
        .step(&mut source, &mut clock, end, Some(&mut host))
        .unwrap();
    host.waiting = false;
    driver
        .step(&mut source, &mut clock, end, Some(&mut host))
        .unwrap();
    assert!(host.completed.is_empty());
    host.queued = Some(43);
    host.waiting = true;
    let turn = driver
        .step(&mut source, &mut clock, end, Some(&mut host))
        .unwrap();
    assert_eq!(
        source.operations,
        ["sample", "poll", "poll", "sample", "poll"]
    );
    assert_eq!(turn.clock_outcome, Some(Outcome::Slow));
    assert_eq!(
        host.completed,
        [Completion {
            token: 43,
            status: 0
        }]
    );
    assert_eq!(driver.stream().offset_us(), None);
}

#[test]
fn only_a_confirmed_unsubmitted_legacy_exchange_can_continue() {
    let dir = Directory::new();
    let mut driver = dir.driver(ClockMethod::Legacy);
    let now = Cell::new(1_000_000_000);
    let mut clock = || Ok(now.get());
    let mut source = Fixture::new(&now);
    let unknown = UsbError {
        kind: Kind::Io,
        errno: libc::ETIMEDOUT,
    };
    source.samples.extend([
        (
            0,
            Err(UsbError {
                kind: Kind::LegacyNotSubmitted,
                errno: 0,
            }),
        ),
        (0, Err(unknown)),
    ]);
    source.reads.push_back(Ok(None));
    let mut host = Host {
        queued: Some(9),
        waiting: true,
        ..Default::default()
    };
    let end = now.get() + 10_000_000;
    let turn = driver
        .step(&mut source, &mut clock, end, Some(&mut host))
        .unwrap();
    assert_eq!(turn.clock_outcome, Some(Outcome::NotSubmitted));
    assert_eq!(
        host.completed,
        [Completion {
            token: 9,
            status: 13
        }]
    );
    host.queued = Some(10);
    let fatal = driver
        .step(&mut source, &mut clock, end, Some(&mut host))
        .unwrap_err();
    assert!(matches!(fatal, DriverError::Usb(error) if error == unknown));
    assert_eq!(
        host.completed.last(),
        Some(&Completion {
            token: 10,
            status: 13
        })
    );
    assert!(matches!(
        driver.step(&mut source, &mut clock, end, None),
        Err(DriverError::Runtime(Error::Closed))
    ));
    assert_eq!(source.operations, ["sample", "poll", "sample"]);
    assert!(driver.into_closed_stream().is_err());
    // The failed driver released the frame lease without needing a separate close.
    dir.driver(ClockMethod::Ctrl1).close().unwrap();
}

#[test]
fn host_can_retire_a_waiter_and_adjust_sensitivity_without_another_transfer() {
    let dir = Directory::new();
    let mut driver = dir.driver(ClockMethod::Ctrl1);
    let now = Cell::new(1_000_000_000);
    let mut clock = || Ok(now.get());
    let mut source = Fixture::new(&now);
    source.samples.push_back((
        0,
        Err(UsbError {
            kind: Kind::Io,
            errno: libc::ETIMEDOUT,
        }),
    ));
    source.reads.push_back(Ok(None));
    let mut host = Host {
        queued: Some(33),
        waiting: true,
        ..Default::default()
    };
    driver
        .step(
            &mut source,
            &mut clock,
            now.get() + 20_000_000,
            Some(&mut host),
        )
        .unwrap();
    driver.set_gaze_sensitivity(0.25).unwrap();
    assert!(driver.set_gaze_sensitivity(-1.).is_err());
    assert_eq!(driver.stream().gaze_sensitivity().unwrap(), 0.25);
    driver.retire_clock_request(&mut host);
    driver.retire_clock_request(&mut host);
    assert_eq!(
        host.completed,
        [Completion {
            token: 33,
            status: 13
        }]
    );
    driver.finish().unwrap();
    assert!(matches!(
        driver.set_gaze_sensitivity(0.5),
        Err(Error::Closed)
    ));
    assert_eq!(source.operations, ["sample", "poll"]);
}

#[test]
fn handoff_after_disconnect_resets_clock_incomplete_packets_and_scheduling() {
    use sranipal_core::{time_sync::Estimator, wire::Framer};
    let dir = Directory::new();
    let mut driver = dir.driver(ClockMethod::Ctrl1);
    let now = Cell::new(1_000_000_000);
    let mut clock = || Ok(now.get());
    let end = now.get() + 100_000_000;
    let mut source = Fixture::new(&now);
    source.samples.push_back((
        0,
        Ok(Sample {
            before: 100,
            after: 100,
            device: 70,
        }),
    ));
    source.reads.push_back(Ok(Some(vec![0xaa; 3])));
    source.reads.push_back(Err(UsbError {
        kind: Kind::Disconnected,
        errno: libc::ENODEV,
    }));
    driver.step(&mut source, &mut clock, end, None).unwrap();
    assert_eq!(driver.stream().offset_us(), Some(30));
    assert!(driver.step(&mut source, &mut clock, end, None).is_err());
    let mut stream = driver.into_closed_stream().unwrap();
    stream
        .reconnect(
            dir.config(),
            &dir.0,
            &[0x505],
            Framer::new(Mode::Service).unwrap(),
            Estimator::default(),
        )
        .unwrap();
    let mut next = EyeDriver::new(stream, ClockMethod::Ctrl1, 2., 2).unwrap();
    let control = Message {
        words: [0x52, 3, 0, 1420, 0],
        payload: vec![],
    };
    source.samples.push_back((
        0,
        Err(UsbError {
            kind: Kind::Io,
            errno: libc::ETIMEDOUT,
        }),
    ));
    source.reads.push_back(Ok(Some(control.encode().unwrap())));
    let turn = next.step(&mut source, &mut clock, end, None).unwrap();
    assert_eq!(turn.clock_outcome, Some(Outcome::NoSample));
    assert_eq!(next.stream().offset_us(), None);
    assert_eq!(turn.controls[0].message, control);
    assert!(!dir.0.join("eye.frame").exists());
}

#[test]
fn host_dispatches_controls_before_any_gaze_from_the_same_read() {
    use crate::eye_stream::tests::wearable;
    #[derive(Clone, Copy, PartialEq, Eq)]
    enum End {
        Continue,
        Close,
        Error,
    }

    for end in [End::Continue, End::Close, End::Error] {
        let dir = Directory::new();
        let mut config = dir.config();
        config.allow_partial = true;
        let stream = EyeStream::open(config, &dir.0, None).unwrap();
        let mut driver = EyeDriver::new(stream, ClockMethod::Ctrl1, 2., 2).unwrap();
        let now = Cell::new(1_000_000_000);
        let mut clock = || Ok(now.get());
        let deadline = now.get() + 100_000_000;
        let mut source = Fixture::new(&now);
        let gaze = |n| wearable(n).message.encode().unwrap();
        let notice = Message {
            words: [0x4e, 0, 0, 3020, 0],
            payload: vec![1],
        };
        let reply = Message {
            words: [0x52, 41, 0, 1230, 0],
            payload: vec![2],
        };
        source.samples.push_back((
            0,
            Ok(Sample {
                before: 1000,
                after: 1000,
                device: 1000,
            }),
        ));
        source.reads.push_back(Ok(Some(gaze(39))));
        assert_eq!(
            driver
                .step(&mut source, &mut clock, deadline, None)
                .unwrap()
                .sequences,
            [39]
        );
        let path = dir.0.join("eye.frame");
        let old = fs::read(&path).unwrap();
        let bytes = [
            gaze(40),
            notice.encode().unwrap(),
            gaze(41),
            reply.encode().unwrap(),
            gaze(42),
        ]
        .concat();
        source.reads.push_back(Ok(Some(bytes)));
        source.samples.push_back((
            0,
            Err(UsbError {
                kind: Kind::Io,
                errno: libc::ETIMEDOUT,
            }),
        ));
        let mut host = Host {
            queued: Some(77),
            waiting: true,
            ..Default::default()
        };
        let mut controls = vec![];
        let result = driver.step_with_dispatch(
            &mut source,
            &mut clock,
            deadline,
            Some(&mut host),
            |port, packet| {
                // The old SDK sequence remains visible even inside the later callback.
                assert_eq!(fs::read(&path).unwrap(), old);
                assert_eq!(port.operations.last(), Some(&"poll"));
                controls.push(packet.message.clone());
                if packet.message.words[3] == 1230 {
                    match end {
                        End::Close => return Ok(Dispatch::Close),
                        End::Error => return Err(Error::Invalid("synthetic host failure")),
                        _ => {}
                    }
                }
                Ok(Dispatch::Continue)
            },
        );
        assert_eq!(controls, [notice, reply]);
        match end {
            End::Continue => {
                let turn = result.unwrap();
                assert!(turn.controls.is_empty() && !turn.closed);
                assert_eq!(turn.sequences, [40, 41, 42]);
                assert!(host.completed.is_empty());
                assert_ne!(fs::read(&path).unwrap(), old);
            }
            End::Close | End::Error => {
                if end == End::Close {
                    let turn = result.unwrap();
                    assert!(turn.controls.is_empty() && turn.sequences.is_empty() && turn.closed);
                } else {
                    assert!(matches!(
                        result,
                        Err(DriverError::Runtime(Error::Invalid(
                            "synthetic host failure"
                        )))
                    ));
                }
                assert!(!path.exists());
                assert_eq!(driver.stream().stats().frames_published, 1);
                assert_eq!(
                    host.completed,
                    [Completion {
                        token: 77,
                        status: 13
                    }]
                );
                assert!(matches!(
                    driver.step(&mut source, &mut clock, deadline, None),
                    Err(DriverError::Runtime(Error::Closed))
                ));
                assert_eq!(driver.into_closed_stream().is_ok(), end == End::Close);
            }
        }
    }
}

mod usb;
