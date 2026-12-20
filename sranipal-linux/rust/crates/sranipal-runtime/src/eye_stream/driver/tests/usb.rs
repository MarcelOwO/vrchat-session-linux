use super::*;
use sranipal_core::wire::{broker::Broker, wrap};
use sranipal_usb::{abi, Profile};
use std::{
    ffi::{c_void, CStr},
    io,
    sync::{Arc, Mutex},
};

#[derive(Default)]
struct Usb {
    fragments: VecDeque<Vec<u8>>,
    // Hold subsequent URBs while an external application drives SDK controls.
    reader_hold: Option<Arc<std::sync::atomic::AtomicBool>>,
    // Record one receive time for processing and publishing this URB, so that
    // an independent reference can replay the exact SDK camera filter clock.
    receive_time_ns: Option<Arc<AtomicU64>>,
    receive_after_last_write: Option<Vec<u8>>,
    clock_ns: Option<Arc<AtomicU64>>,
    poll_timeouts_ms: Option<Arc<Mutex<Vec<u32>>>>,
    /// Expected bulk OUT writes and optional short usbfs counts.
    writes: VecDeque<(Vec<u8>, Option<usize>)>,
    calls: Arc<Mutex<Vec<u64>>>,
    channel_controls: VecDeque<(u8, u16)>,
    submitted: VecDeque<usize>,
    discarded: VecDeque<usize>,
}
mod acquisition;
mod startup;
// SAFETY: only SUBMIT retains a URB. REAP returns exclusive access and close
// forgets all addresses before the device releases their allocations.
unsafe impl Kernel for Usb {
    fn open(&mut self, _: &CStr) -> io::Result<i32> {
        Ok(11)
    }
    fn usb_node(&mut self, _: i32) -> io::Result<bool> {
        Ok(true)
    }
    fn descriptor(&mut self, _: i32) -> io::Result<Vec<u8>> {
        let mut b = vec![0; 18];
        b[..2].copy_from_slice(&[18, 1]);
        b[8..12].copy_from_slice(&[4, 0x21, 0xf, 2]);
        Ok(b)
    }
    unsafe fn ioctl(&mut self, _: i32, op: u64, arg: *mut c_void) -> io::Result<i32> {
        self.calls.lock().unwrap().push(op);
        match op {
            abi::CLAIM | abi::RELEASE => Ok(0),
            abi::CONTROL => {
                let control = &*arg.cast::<abi::Control>();
                if control.typ == 0x41 {
                    assert_eq!(control.length, 0);
                    assert_eq!(
                        self.channel_controls.pop_front(),
                        Some((control.request, control.value))
                    );
                    return Ok(0);
                }
                assert_eq!(
                    (control.typ, control.request, control.length),
                    (0xc1, 0x46, 8)
                );
                std::ptr::copy_nonoverlapping(
                    900_000u64.to_le_bytes().as_ptr(),
                    control.data.cast::<u8>(),
                    8,
                );
                Ok(8)
            }
            abi::BULK => {
                let bulk = &*arg.cast::<abi::Bulk>();
                if bulk.endpoint == 0x05 {
                    let (expected, count) = self.writes.pop_front().expect("unexpected bulk OUT");
                    assert_eq!(
                        std::slice::from_raw_parts(bulk.data.cast::<u8>(), bulk.length as usize),
                        expected
                    );
                    if self.writes.is_empty() {
                        self.fragments.extend(self.receive_after_last_write.take());
                    }
                    return Ok(count.unwrap_or(expected.len()) as i32);
                }
                assert_eq!(bulk.endpoint, 0x83);
                let chunk = self
                    .fragments
                    .pop_front()
                    .ok_or_else(|| io::Error::from_raw_os_error(libc::ENODEV))?;
                assert!(chunk.len() <= bulk.length as usize);
                std::ptr::copy_nonoverlapping(chunk.as_ptr(), bulk.data.cast::<u8>(), chunk.len());
                Ok(chunk.len() as i32)
            }
            abi::SUBMIT => {
                let address = arg as usize;
                assert!(!self.submitted.contains(&address));
                self.submitted.push_back(address);
                Ok(0)
            }
            abi::DISCARD => {
                let address = arg as usize;
                let i = self.submitted.iter().position(|&p| p == address).unwrap();
                self.submitted.remove(i);
                self.discarded.push_back(address);
                Ok(0)
            }
            abi::REAP => {
                let address = if let Some(address) = self.discarded.pop_front() {
                    address
                } else {
                    let bytes = self
                        .fragments
                        .pop_front()
                        .expect("unexpected platform read");
                    let address = self.submitted.pop_front().unwrap();
                    let urb = &mut *(address as *mut abi::Urb);
                    assert!(bytes.len() <= urb.buffer_length as usize);
                    std::ptr::copy_nonoverlapping(
                        bytes.as_ptr(),
                        urb.buffer.cast::<u8>(),
                        bytes.len(),
                    );
                    urb.actual_length = bytes.len() as i32;
                    if let Some(tick) = &self.receive_time_ns {
                        tick.store(crate::monotonic_ns().unwrap(), Ordering::Relaxed);
                    }
                    address
                };
                *arg.cast::<*mut c_void>() = address as *mut c_void;
                Ok(0)
            }
            _ => panic!("unexpected ioctl {op}"),
        }
    }
    fn now(&self) -> io::Result<f64> {
        Ok(self.clock_ns.as_ref().map_or(1., |clock| {
            clock.load(Ordering::Relaxed) as f64 / 1_000_000_000.
        }))
    }
    fn now_us(&self) -> io::Result<u64> {
        Ok(self
            .clock_ns
            .as_ref()
            .map_or(1_000_000, |clock| clock.load(Ordering::Relaxed) / 1_000))
    }
    fn poll(&mut self, _: i32, timeout_ms: u32) -> io::Result<i16> {
        if let Some(tick) = &self.receive_time_ns {
            tick.store(0, Ordering::Relaxed);
        }
        if let Some(timeouts) = self.poll_timeouts_ms.as_ref() {
            timeouts.lock().unwrap().push(timeout_ms);
        }
        assert!(!self.submitted.is_empty());
        if self
            .reader_hold
            .as_ref()
            .is_some_and(|hold| hold.load(Ordering::Acquire))
        {
            std::thread::sleep(std::time::Duration::from_millis(1));
            return Ok(0);
        }
        Ok(if self.fragments.is_empty() {
            0
        } else {
            libc::POLLOUT
        })
    }
    fn close(&mut self, _: i32) -> io::Result<()> {
        self.submitted.clear();
        self.discarded.clear();
        assert!(
            self.channel_controls.is_empty(),
            "expected an additional channel control"
        );
        assert!(self.writes.is_empty(), "expected an additional bulk OUT");
        Ok(())
    }
}

#[test]
fn established_device_adapter_samples_ctrl1_and_returns_fragmented_bulk_replies() {
    let dir = Directory::new();
    let mut driver = dir.driver(ClockMethod::Ctrl1);
    let msg = Message {
        words: [0x52, 33, 1660, 0, 0],
        payload: vec![1, 2, 3],
    };
    let bytes = msg.encode().unwrap();
    let calls = Arc::new(Mutex::new(Vec::new()));
    let kernel = Usb {
        calls: calls.clone(),
        fragments: [bytes[..7].to_vec(), bytes[7..].to_vec()].into(),
        ..Usb::default()
    };
    let mut device = Device::open(kernel, "/dev/bus/usb/001/002", Profile::Revision, None).unwrap();
    let mut clock = || Ok(1_000_000_000);
    let first = driver
        .step(&mut device, &mut clock, 2_000_000_000, None)
        .unwrap();
    assert_eq!(first.clock_outcome, Some(Outcome::Accepted));
    assert_eq!(driver.stream().offset_us(), Some(100_000));
    assert!(first.polled && first.controls.is_empty());
    let second = driver
        .step(&mut device, &mut clock, 2_000_000_000, None)
        .unwrap();
    assert_eq!(second.controls.len(), 1);
    assert_eq!(second.controls[0].message, msg);
    let third = driver
        .step(&mut device, &mut clock, 2_000_000_000, None)
        .unwrap_err();
    assert!(
        matches!(third, DriverError::Usb(e) if e.kind == Kind::Disconnected && e.errno == libc::ENODEV)
    );
    device.close();
    assert_eq!(
        *calls.lock().unwrap(),
        [
            abi::CLAIM,
            abi::CONTROL,
            abi::BULK,
            abi::BULK,
            abi::BULK,
            abi::RELEASE
        ]
    );
}

fn config() -> ShutdownConfig {
    ShutdownConfig {
        outgoing: Mode::ExcludesPrefix,
        request_timeout: 1.,
        deadline_ns: 2_000_000_000,
        guard: Default::default(),
    }
}

fn unsubscribe(id: u32, stream: u32) -> Vec<u8> {
    let payload = sranipal_core::control::command_payload(1230, &stream.to_le_bytes()).unwrap();
    let msg = Message {
        words: [0x51, id, 0, 1230, 0],
        payload,
    };
    wrap(&msg.encode().unwrap(), 0, true).unwrap()
}

fn ack(id: u32) -> Vec<u8> {
    let msg = Message {
        words: [0x52, id, 0, 1230, 0],
        payload: vec![],
    };
    wrap(&msg.encode().unwrap(), 0, false).unwrap()
}

fn stream(dir: &Directory) -> EyeStream {
    let mut config = dir.config();
    config.mode = Mode::Total;
    config.allow_partial = true;
    EyeStream::open_subscribed(config, &dir.0, None, &[0x509, 0x505, 0x509]).unwrap()
}

fn gaze(sequence: u32) -> Vec<u8> {
    use crate::eye_stream::tests::wearable;
    wrap(&wearable(sequence).message.encode().unwrap(), 2, false).unwrap()
}

#[test]
fn stopping_uses_the_established_framer_and_quiesces_clock_and_publication_until_ack() {
    let dir = Directory::new();
    let mut driver = EyeDriver::new(stream(&dir), ClockMethod::Ctrl1, 2., 2).unwrap();
    let partial = gaze(42);
    let now = 1_000_000_000;
    let mut clock = || Ok(now);
    let calls = Arc::new(Mutex::new(Vec::new()));
    let mut kernel = Usb {
        fragments: [
            [gaze(41), partial[..19].to_vec()].concat(),
            [partial[19..].to_vec(), ack(2)].concat(),
            [gaze(43), ack(3)].concat(),
        ]
        .into(),
        calls: calls.clone(),
        ..Usb::default()
    };
    kernel
        .writes
        .extend([(unsubscribe(2, 0x505), None), (unsubscribe(3, 0x509), None)]);
    let mut device = Device::open(kernel, "/dev/bus/usb/001/002", Profile::Revision, None).unwrap();
    let path = dir.0.join("eye.frame");
    assert_eq!(
        driver
            .step(&mut device, &mut clock, now + 1_000_000, None)
            .unwrap()
            .sequences,
        [41]
    );
    let old = fs::read(&path).unwrap();
    let mut broker = Broker::new(8).unwrap();
    broker.commit(1, 1220, 0., 1.).unwrap();
    broker.accept(1, 1220, 0.).unwrap();

    // Leave an SDK clock request in the driver's existing retry schedule.
    let ticks = Cell::new(now);
    let mut clock_port = Fixture::new(&ticks);
    clock_port.samples.push_back((
        0,
        Err(UsbError {
            kind: Kind::Io,
            errno: libc::ETIMEDOUT,
        }),
    ));
    clock_port.reads.push_back(Ok(None));
    let mut host = Host {
        queued: Some(7),
        waiting: true,
        ..Default::default()
    };
    driver
        .step(
            &mut clock_port,
            &mut clock,
            now + 1_000_000,
            Some(&mut host),
        )
        .unwrap();
    assert!(host.completed.is_empty());

    let mut stop = driver
        .start_shutdown(&mut device, &mut broker, config(), now, Some(&mut host))
        .unwrap();
    assert_eq!(stop.remaining(), [0x509, 0x505]);
    assert!(!stop.poll(&mut clock, now + 1_000_000).unwrap());
    assert_eq!(stop.remaining(), [0x509]);
    assert_eq!(fs::read(&path).unwrap(), old);
    assert_eq!(stop.stream().stats().frames_published, 1);
    assert!(stop.poll(&mut clock, now + 1_000_000).unwrap());
    assert!(stop.remaining().is_empty());
    assert!(!path.exists());
    assert_eq!(stop.stream().stats().streaming_wearable_events, 1);
    drop(stop);
    assert!(!device.is_open());
    assert_eq!(
        host.completed,
        [Completion {
            token: 7,
            status: 13
        }]
    );
    assert_eq!(broker.info(), (1, 4, 0));
    assert!(driver.into_closed_stream().is_ok());
    assert_eq!(
        *calls.lock().unwrap(),
        [
            abi::CLAIM,
            abi::CONTROL,
            abi::BULK,
            abi::BULK,
            abi::BULK,
            abi::BULK,
            abi::BULK,
            abi::RELEASE
        ]
    );
}

#[test]
fn abandoned_or_partially_written_stop_retires_the_transport_once() {
    for partial in [false, true] {
        let dir = Directory::new();
        let mut driver = EyeDriver::new(stream(&dir), ClockMethod::Ctrl1, 2., 2).unwrap();
        let mut broker = Broker::new(8).unwrap();
        let calls = Arc::new(Mutex::new(Vec::new()));
        let kernel = Usb {
            calls: calls.clone(),
            writes: [(unsubscribe(1, 0x505), partial.then_some(1))].into(),
            ..Usb::default()
        };
        let mut device =
            Device::open(kernel, "/dev/bus/usb/001/002", Profile::Revision, None).unwrap();
        let result = driver.start_shutdown(&mut device, &mut broker, config(), 1_000_000_000, None);
        assert_eq!(result.is_err(), partial);
        drop(result);
        assert!(!device.is_open());
        assert_eq!(broker.info(), (1, 2, 0));
        assert!(driver.into_closed_stream().is_err());
        assert_eq!(
            *calls.lock().unwrap(),
            [abi::CLAIM, abi::BULK, abi::RELEASE]
        );
        dir.driver(ClockMethod::Ctrl1).close().unwrap();
    }
}

#[test]
fn actual_platform_adapter_closes_the_established_channel_and_reaps_the_input_queue() {
    let dir = Directory::new();
    let mode = Mode::Platform(3);
    let stream = EyeStream::open_subscribed(
        StreamConfig {
            mode,
            ..dir.config()
        },
        &dir.0,
        None,
        &[0x505],
    )
    .unwrap();
    let mut driver = EyeDriver::new(stream, ClockMethod::Ctrl1, 2., 2).unwrap();
    let mut broker = Broker::new(8).unwrap();
    let calls = Arc::new(Mutex::new(Vec::new()));
    let inner = unsubscribe(1, 0x505);
    let expected = sranipal_core::wire::platform_writes(&inner[8..], 3)
        .unwrap()
        .pop()
        .unwrap();
    let response = ack(1);
    let kernel = Usb {
        channel_controls: [(0x41, 3), (0x42, 3)].into(),
        fragments: [wrap(&response[8..], 1 << 3, false).unwrap()].into(),
        writes: [(expected, None)].into(),
        calls: calls.clone(),
        ..Usb::default()
    };
    let mut device = Device::open(kernel, "/dev/bus/usb/001/002", Profile::Platform, None).unwrap();
    device.channel(3, true, 2.).unwrap();
    let c = ShutdownConfig {
        outgoing: mode,
        ..config()
    };
    let mut stop = driver
        .start_shutdown(&mut device, &mut broker, c, 1_000_000_000, None)
        .unwrap();
    assert!(stop.poll(&mut || Ok(1_000_000_000), 2_000_000_000).unwrap());
    drop(stop);
    assert!(!device.is_open());
    assert_eq!(
        *calls.lock().unwrap(),
        [
            abi::CLAIM,
            abi::SUBMIT,
            abi::SUBMIT,
            abi::SUBMIT,
            abi::SUBMIT,
            abi::CONTROL,
            abi::BULK,
            abi::REAP,
            abi::SUBMIT,
            abi::CONTROL,
            abi::DISCARD,
            abi::DISCARD,
            abi::DISCARD,
            abi::DISCARD,
            abi::REAP,
            abi::REAP,
            abi::REAP,
            abi::REAP,
            abi::RELEASE
        ]
    );
}

#[test]
fn preflight_refuses_a_busy_host_wrong_channel_or_unspecified_subscriptions_without_io() {
    let dir = Directory::new();
    let mut driver = EyeDriver::new(stream(&dir), ClockMethod::Ctrl1, 2., 2).unwrap();
    let mut broker = Broker::new(8).unwrap();
    let calls = Arc::new(Mutex::new(Vec::new()));
    let kernel = Usb {
        calls: calls.clone(),
        ..Usb::default()
    };
    let mut device = Device::open(kernel, "/dev/bus/usb/001/002", Profile::Revision, None).unwrap();
    for guard in [
        ShutdownGuard {
            device_control_busy: true,
            ..Default::default()
        },
        ShutdownGuard {
            calibration_busy: true,
            ..Default::default()
        },
        ShutdownGuard {
            calibration_active: true,
            ..Default::default()
        },
    ] {
        let c = ShutdownConfig { guard, ..config() };
        assert!(driver
            .start_shutdown(&mut device, &mut broker, c, 1_000_000_000, None)
            .is_err());
    }
    for c in [
        ShutdownConfig {
            outgoing: Mode::Platform(1),
            ..config()
        },
        ShutdownConfig {
            deadline_ns: 1_000_000_000,
            ..config()
        },
        ShutdownConfig {
            request_timeout: f64::NAN,
            ..config()
        },
    ] {
        assert!(driver
            .start_shutdown(&mut device, &mut broker, c, 1_000_000_000, None)
            .is_err());
    }
    driver.set_gaze_sensitivity(0.3).unwrap();
    driver.close().unwrap();
    let mut wildcard = dir.driver(ClockMethod::Ctrl1);
    let c = ShutdownConfig {
        outgoing: Mode::Service,
        ..config()
    };
    assert!(wildcard
        .start_shutdown(&mut device, &mut broker, c, 1_000_000_000, None)
        .is_err());
    assert_eq!(broker.info(), (0, 1, 0));
    assert!(device.is_open());
    assert_eq!(*calls.lock().unwrap(), [abi::CLAIM]);
}
