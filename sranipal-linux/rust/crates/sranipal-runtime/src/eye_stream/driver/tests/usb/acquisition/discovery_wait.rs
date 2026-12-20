use super::*;
use crate::{
    eye_connection::{ConnectionOptions, Platform},
    eye_wake::fixture::Mock,
};

struct DeviceWait<F> {
    remaining: VecDeque<Tracker>,
    clock: Arc<AtomicU64>,
    sleeps: Vec<Duration>,
    change_inventory: F,
}

impl<F: FnMut(usize)> Platform for DeviceWait<F> {
    type Usb = Tracker;
    type Hid = Mock;
    fn hid(&mut self) -> Mock {
        panic!("USB-only enumeration requested an HTC worker");
    }
    fn usb(&mut self) -> Tracker {
        self.remaining
            .pop_front()
            .expect("unexpected extra USB scan")
    }
    fn sleep(&mut self, duration: Duration) {
        assert!(!duration.is_zero() && duration <= Duration::from_millis(200));
        self.sleeps.push(duration);
        self.clock
            .fetch_add(duration.as_nanos() as u64, Ordering::Relaxed);
        (self.change_inventory)(self.sleeps.len());
    }
}

fn unopened(fault: Fault, clock: &Arc<AtomicU64>) -> Tracker {
    Tracker {
        fault,
        usb: Usb {
            clock_ns: Some(clock.clone()),
            ..Default::default()
        },
        audit: Default::default(),
    }
}

fn wait(millis: u64) -> ConnectionOptions {
    ConnectionOptions {
        device_wait: Some(Duration::from_millis(millis)),
        wake_on_discovery: false,
    }
}

#[test]
fn access_wait_keeps_the_first_port_while_its_node_is_replaced_and_a_sibling_appears() {
    for errno in [libc::EACCES, libc::ENOENT, libc::ENODEV] {
        let temp = Directory::new();
        let (mut cfg, mut final_device) = setup(&temp.0, Fault::None);
        let clock = final_device.usb.clock_ns.as_ref().unwrap().clone();
        // Udev takes 400 ms to expose the returning unit. Its protocol gets
        // the configured 100 ms handshake budget once that unit can open.
        cfg.acquisition.startup.deadline_ns = clock.load(Ordering::Relaxed) + 100_000_000;
        let first = unopened(Fault::OpenErr(errno), &clock);
        let first_audit = first.audit.clone();
        let absent = unopened(Fault::None, &clock);
        let absent_audit = absent.audit.clone();
        let final_audit = final_device.audit.clone();
        handshake(&mut final_device);
        final_device
            .usb
            .fragments
            .back_mut()
            .unwrap()
            .extend(wrap(&gaze(82)[8..], 1, false).unwrap());
        queue_request(
            &mut final_device.usb,
            8,
            1230,
            &0x505u32.to_le_bytes(),
            vec![],
        );
        final_device.usb.receive_after_last_write = final_device.usb.fragments.pop_back();
        final_device.usb.channel_controls.push_back((0x42, 0));
        let entries = cfg.acquisition.sysfs_root.join("bus/usb/devices");
        let port = entries.join("2-3.4");
        let hidden = temp.0.join("temporarily-removed");
        let sibling = entries.join("2-3.5");
        let mut p = DeviceWait {
            remaining: [first, absent, final_device].into(),
            clock: clock.clone(),
            sleeps: vec![],
            change_inventory: |n| match n {
                1 => {
                    fs::rename(&port, &hidden).unwrap();
                    fs::create_dir(&sibling).unwrap();
                    for a in ["idVendor", "idProduct", "busnum"] {
                        fs::copy(hidden.join(a), sibling.join(a)).unwrap();
                    }
                    fs::write(sibling.join("devnum"), b"32").unwrap();
                }
                2 => {
                    fs::write(hidden.join("devnum"), b"27").unwrap();
                    fs::rename(&hidden, &port).unwrap();
                }
                _ => panic!("pinned unit did not resume at its new USB address"),
            },
        };
        let frame = cfg.frame_dir.join("eye.frame");
        let output = EyePublisher::new(&cfg.frame_dir).unwrap();
        let mut polls = 0;
        let report = wait(2000).run_with(
            &mut p,
            cfg,
            None,
            output,
            &mut || Ok(clock.load(Ordering::Relaxed)),
            &mut || {
                polls += 1;
                assert!(polls < 1000, "did not publish the recovered gaze frame");
                frame.exists()
            },
        );
        assert_eq!(report.outcome, "stopped", "{report:?}");
        assert!(report.established && report.shutdown_acknowledged);
        assert_eq!(report.frames_published, 1);
        assert!(p.remaining.is_empty() && !frame.exists());
        assert_eq!(p.sleeps, [Duration::from_millis(200); 2]);
        let failed = first_audit.lock().unwrap();
        assert_eq!(failed.opens, ["/dev/bus/usb/002/019"]);
        assert!(failed.operations.is_empty() && failed.closes == 0);
        assert!(absent_audit.lock().unwrap().opens.is_empty());
        let successful = final_audit.lock().unwrap();
        assert_eq!(successful.opens, ["/dev/bus/usb/002/027"]);
        assert_eq!(successful.bulk_requests.last(), Some(&(8, 1230)));
        assert_eq!(successful.closes, 1);
    }
}

#[test]
fn wait_expiry_retains_open_permission_and_node_disappearance_as_distinct_failures() {
    for overall_expires in [false, true] {
        for errno in [libc::EPERM, libc::ENOENT, libc::ENODEV] {
            let temp = Directory::new();
            let (mut cfg, first) = setup(&temp.0, Fault::OpenErr(errno));
            let clock = first.usb.clock_ns.as_ref().unwrap().clone();
            let start = clock.load(Ordering::Relaxed);
            if overall_expires {
                cfg.deadline_ns = Some(start + 375_000_000);
            }
            let second = unopened(Fault::OpenErr(errno), &clock);
            let audits = [first.audit.clone(), second.audit.clone()];
            let mut p = DeviceWait {
                remaining: [first, second].into(),
                clock: clock.clone(),
                sleeps: vec![],
                change_inventory: |_| {},
            };
            let output = EyePublisher::new(&cfg.frame_dir).unwrap();
            let report = wait(if overall_expires { 1000 } else { 375 }).run_with(
                &mut p,
                cfg,
                None,
                output,
                &mut || Ok(clock.load(Ordering::Relaxed)),
                &mut || false,
            );
            assert!(
                report.error.is_some() && report.wait_for_usb,
                "overall={overall_expires}, errno={errno}, {report:?}"
            );
            assert_eq!(report.usb_missing, errno == libc::ENOENT);
            assert_eq!(
                report.outcome,
                if errno == libc::ENODEV {
                    "disconnected"
                } else {
                    "error"
                }
            );
            assert_eq!(report.topology.as_deref(), Some("2-3.4"));
            assert_eq!(
                p.sleeps,
                [Duration::from_millis(200), Duration::from_millis(175)]
            );
            assert_eq!(clock.load(Ordering::Relaxed) - start, 375_000_000);
            for audit in audits {
                let log = audit.lock().unwrap();
                assert_eq!(log.opens, ["/dev/bus/usb/002/019"]);
                assert!(log.operations.is_empty() && log.closes == 0);
            }
        }
    }
}
