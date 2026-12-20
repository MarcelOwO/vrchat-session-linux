use super::*;
use crate::{
    eye_connection::{ConnectionOptions, Platform},
    eye_wake::fixture::{install_status, Mock},
};
use sranipal_core::eye_reconnect::Identity;

fn stream_one(eye: &mut Tracker) {
    handshake(eye);
    eye.usb
        .fragments
        .back_mut()
        .unwrap()
        .extend(wrap(&gaze(51)[8..], 1, false).unwrap());
    queue_request(&mut eye.usb, 8, 1230, &0x505u32.to_le_bytes(), vec![]);
    // The unsubscribe ACK becomes readable only after its corresponding write.
    eye.usb.receive_after_last_write = eye.usb.fragments.pop_back();
    eye.usb.channel_controls.push_back((0x42, 0));
}

struct ColdTracker {
    visible: std::path::PathBuf,
    hidden: std::path::PathBuf,
    hid: Mock,
    usb: VecDeque<Tracker>,
    hid_attempts: u32,
    waits: u32,
}

impl Platform for ColdTracker {
    type Hid = Mock;
    type Usb = Tracker;
    fn hid(&mut self) -> Mock {
        self.hid_attempts += 1;
        self.hid.clone()
    }
    fn usb(&mut self) -> Tracker {
        self.usb.pop_front().expect("extra USB open attempt")
    }
    fn sleep(&mut self, duration: Duration) {
        self.waits += 1;
        assert!(duration <= Duration::from_millis(200));
        assert_eq!(
            self.hid.feature_reports().len(),
            1,
            "expected one status request"
        );
        let mut status = vec![0; 64];
        status[..3].copy_from_slice(&[3, 0xd0, 0x2c]);
        status[61..].copy_from_slice(&[1, 2, 3]);
        self.hid.push_report(status);
        wait_for(|| self.hid.feature_reports().len() == 2);
        assert_eq!(&self.hid.feature_reports()[1][47..50], &[245, 137, 201]);
        fs::rename(&self.hidden, &self.visible).unwrap();
    }
}

fn wait_for(mut ready: impl FnMut() -> bool) {
    let until = Instant::now() + Duration::from_secs(2);
    while !ready() {
        assert!(Instant::now() < until, "simulated device timed out");
        std::thread::sleep(Duration::from_millis(1));
    }
}

#[test]
fn hid_response_enumerates_the_eye_and_the_live_worker_retires_with_it() {
    for unplug_hid in [false, true] {
        let tree = Directory::new();
        let (config, mut eye) = setup(&tree.0, Fault::None);
        let sysfs = &config.acquisition.sysfs_root;
        let visible = sysfs.join("bus/usb/devices/2-3.4");
        let hidden = tree.0.join("hidden-eye");
        fs::rename(&visible, &hidden).unwrap();
        let hid = install_status(sysfs, "hidraw27", "2-3.5");
        stream_one(&mut eye);
        let audit = eye.audit.clone();
        let mut now = checked_clock(&eye.usb);
        let absent = Tracker {
            usb: Usb::default(),
            fault: Fault::None,
            audit: Default::default(),
        };
        let mut platform = ColdTracker {
            visible,
            hidden,
            hid: hid.clone(),
            usb: [absent, eye].into(),
            hid_attempts: 0,
            waits: 0,
        };
        let options = ConnectionOptions {
            device_wait: Some(Duration::from_secs(3)),
            wake_on_discovery: true,
        };
        let output = EyePublisher::new(&config.frame_dir).unwrap();
        let frame = config.frame_dir.join("eye.frame");
        let mut saw_gaze = false;
        let deadline = Instant::now() + Duration::from_secs(4);
        let report = options.run_with(&mut platform, config, None, output, &mut now, &mut || {
            assert!(
                Instant::now() < deadline,
                "expected a fresh SDK frame and bounded shutdown"
            );
            if !saw_gaze && frame.is_file() {
                let bytes = fs::read(&frame).unwrap();
                assert_eq!(&bytes[..8], b"SRLINUX1");
                assert_eq!(u32::from_le_bytes(bytes[28..32].try_into().unwrap()), 51);
                assert_eq!(hid.closes(), 0);
                saw_gaze = true;
                if unplug_hid {
                    hid.push_report(vec![]);
                    wait_for(|| hid.closes() == 1);
                }
            }
            saw_gaze && !unplug_hid
        });
        assert!(saw_gaze && !frame.exists(), "{report:?}");
        assert!(report.established && report.shutdown_acknowledged);
        assert_eq!(report.frames_published, 1);
        assert_eq!(
            report.outcome,
            if unplug_hid {
                "disconnected"
            } else {
                "stopped"
            },
            "{report:?}"
        );
        assert_eq!(report.error.is_some(), unplug_hid);
        assert_eq!(report.topology.as_deref(), Some("2-3.4"));
        assert_eq!(report.hid_port.as_deref(), Some("2-3.5"));
        assert_eq!(report.hid_serial.as_deref(), Some(b"vive-hid".as_slice()));
        let stats = report.hid.unwrap();
        assert!(stats.joined);
        assert_eq!(
            (
                stats.status_requests_sent,
                stats.valid_status_reports,
                stats.keepalive_responses_sent
            ),
            (1, 1, 1)
        );
        assert_eq!(
            (platform.hid_attempts, platform.waits, hid.closes()),
            (1, 1, 1)
        );
        assert!(platform.usb.is_empty());
        let usb = audit.lock().unwrap();
        assert_eq!((usb.opens.len(), usb.closes), (1, 1));
        assert_eq!(usb.bulk_requests.last(), Some(&(8, 1230)));
        assert_eq!(usb.controls.last(), Some(&(0x41, 0x42)));
    }
}

struct ReturningTracker {
    root: std::path::PathBuf,
    hid: Mock,
    usb: Option<Tracker>,
    replacement: bool,
    waits: u32,
}

#[test]
fn stop_or_timeout_during_hid_verification_never_submits_the_status_request() {
    for reason in ["signal", "duration", "wait"] {
        let tree = Directory::new();
        let (mut config, eye) = setup(&tree.0, Fault::None);
        let root = config.acquisition.sysfs_root.clone();
        let hid = install_status(&root, "hidraw10", "2-3.5");
        let mut platform = ReturningTracker {
            root,
            hid: hid.clone(),
            usb: Some(eye),
            replacement: true,
            waits: 0,
        };
        let base = crate::monotonic_ns().unwrap();
        let limit = Duration::from_millis(500);
        let expired = base + limit.as_nanos() as u64;
        if reason == "duration" {
            config.deadline_ns = Some(expired);
        }
        let options = ConnectionOptions {
            device_wait: Some(limit),
            wake_on_discovery: true,
        };
        let output = EyePublisher::new(&config.frame_dir).unwrap();
        let report = options.run_with(
            &mut platform,
            config,
            None,
            output,
            &mut || {
                Ok(if reason != "signal" && hid.serial_reads() > 0 {
                    expired
                } else {
                    base
                })
            },
            &mut || reason == "signal" && hid.serial_reads() > 0,
        );
        let outcome = match reason {
            "signal" => "stopped",
            "duration" => "duration",
            _ => "error",
        };
        assert_eq!(report.outcome, outcome, "{report:?}");
        assert_eq!(report.error.is_some(), reason == "wait");
        assert_eq!(report.stage, "discovery");
        assert!(report.hid.is_none() && !report.established);
        assert_eq!(report.frames_published, 0);
        assert_eq!(
            (hid.serial_reads(), hid.closes(), platform.waits),
            (1, 1, 0)
        );
        assert!(hid.feature_reports().is_empty());
        assert!(platform.usb.is_some());
    }
}
impl Platform for ReturningTracker {
    type Hid = Mock;
    type Usb = Tracker;
    fn hid(&mut self) -> Mock {
        self.hid.clone()
    }
    fn usb(&mut self) -> Tracker {
        assert!(
            !self.replacement,
            "USB must wait for verification of the paired HTC serial"
        );
        self.usb.take().expect("unexpected additional generation")
    }
    fn sleep(&mut self, duration: Duration) {
        self.waits += 1;
        assert_eq!(self.waits, 1);
        assert!(duration <= Duration::from_millis(200));
        assert!(self.hid.feature_reports().is_empty());
        fs::remove_dir_all(self.root.join("class/hidraw/hidraw10")).unwrap();
        self.hid = install_status(&self.root, "hidraw26", "2-3.5");
        if self.replacement {
            self.hid.set_serial(b"another-htc");
        }
    }
}

#[test]
fn paired_hid_acl_retry_rediscovers_renumbered_node_and_verifies_serial_before_usb() {
    for replacement in [false, true] {
        let tree = Directory::new();
        let (config, mut eye) = setup(&tree.0, Fault::None);
        let root = config.acquisition.sysfs_root.clone();
        let initial = install_status(&root, "hidraw10", "2-3.5");
        initial.set_open_error(Some(libc::EACCES));
        stream_one(&mut eye);
        let mut now = checked_clock(&eye.usb);
        let audit = eye.audit.clone();
        let mut platform = ReturningTracker {
            root,
            hid: initial.clone(),
            usb: Some(eye),
            replacement,
            waits: 0,
        };
        let bound = Identity {
            usb_port: "2-3.4".into(),
            unit_serial: "unit".into(),
            hid_port: Some("2-3.5".into()),
            hid_serial: Some(b"vive-hid".to_vec()),
        };
        let options = ConnectionOptions {
            device_wait: Some(Duration::from_secs(3)),
            wake_on_discovery: true,
        };
        let output = EyePublisher::new(&config.frame_dir).unwrap();
        let path = config.frame_dir.join("eye.frame");
        let mut observed = false;
        let until = Instant::now() + Duration::from_secs(4);
        let report = options.run_with(
            &mut platform,
            config,
            Some(&bound),
            output,
            &mut now,
            &mut || {
                assert!(
                    Instant::now() < until,
                    "timed out waiting for the returning device"
                );
                observed |= path.is_file();
                observed
            },
        );
        assert_eq!(platform.waits, 1);
        assert_eq!(initial.opened_nodes(), ["/dev/hidraw10"]);
        assert!(initial.feature_reports().is_empty());
        assert_eq!(initial.closes(), 0); // ACL denial never yielded an fd.
        assert_eq!(platform.hid.opened_nodes(), ["/dev/hidraw26"]);
        assert_eq!(platform.hid.closes(), 1);
        assert!(!path.exists());
        let usb = audit.lock().unwrap();
        if replacement {
            assert_eq!(
                (report.outcome, report.stage),
                ("error", "wake"),
                "{report:?}"
            );
            assert!(report.error.as_deref().unwrap().contains("serial"));
            assert!(!report.established && !observed);
            assert!(usb.opens.is_empty() && usb.operations.is_empty());
            assert!(platform.hid.feature_reports().is_empty());
        } else {
            assert!(
                observed && report.established && report.shutdown_acknowledged,
                "{report:?}"
            );
            assert_eq!(report.outcome, "stopped");
            assert_eq!(report.frames_published, 1);
            assert_eq!(report.hid_port.as_deref(), bound.hid_port.as_deref());
            assert_eq!(report.hid_serial, bound.hid_serial);
            assert_eq!(platform.hid.feature_reports().len(), 1);
            assert_eq!(usb.opens, ["/dev/bus/usb/002/019"]);
            assert_eq!(usb.closes, 1);
        }
    }
}
