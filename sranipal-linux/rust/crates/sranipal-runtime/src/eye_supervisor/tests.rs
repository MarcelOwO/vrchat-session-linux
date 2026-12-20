use super::*;
use std::{
    cell::Cell,
    fs,
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering},
};

const BASE: u64 = 1_000_000_000;

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        static ID: AtomicU64 = AtomicU64::new(0);
        Self(std::env::temp_dir().join(format!(
            "srl-native-recovery-{}-{}",
            std::process::id(),
            ID.fetch_add(1, Ordering::Relaxed)
        )))
    }
    fn config(&self) -> GenerationConfig {
        GenerationConfig::wearable(
            self.0.join("frames"),
            self.0.join("absent-sysfs"),
            BASE,
            None,
        )
        .unwrap()
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn learned(max_retries: u64) -> RecoveryConfig {
    RecoveryConfig {
        mode: RecoveryMode::AfterStreaming,
        max_retries,
        interval: Duration::from_secs(1),
    }
}
fn disconnected(established: bool) -> GenerationReport {
    GenerationReport {
        outcome: "disconnected",
        stage: if established { "streaming" } else { "startup" },
        error: Some("test USB unplug".into()),
        topology: Some("2-3.4".into()),
        unit_serial: Some("VIVE TEST".into()),
        hid_port: Some("2-3.1".into()),
        hid_serial: Some(vec![0, 255, 65]),
        established,
        ..Default::default()
    }
}

#[test]
fn pins_streaming_usb_and_hid_identity_and_preserves_the_overall_budget() {
    let tmp = Fixture::new();
    let mut config = tmp.config();
    config.duration = Some(Duration::from_secs(3));
    config.acquisition.startup.deadline_ns = BASE + 2_000_000_000;
    let time = Cell::new(BASE);
    let frame_dir = config.frame_dir.clone();
    let mut calls = 0;
    let report = supervise(
        config,
        learned(2),
        &mut || Ok(time.get()),
        &mut || false,
        |d| {
            assert!(d <= Duration::from_millis(100));
            // Both the previous generation and its temporary SDK frame have retired.
            assert!(matches!(
                EyePublisher::new(&frame_dir),
                Err(Error::WriterBusy(_))
            ));
            time.set(time.get() + d.as_nanos() as u64);
        },
        |cfg, id, _output, _, _| {
            calls += 1;
            assert!(matches!(
                EyePublisher::new(&frame_dir),
                Err(Error::WriterBusy(_))
            ));
            assert!(cfg.require_bindable_serial);
            assert_eq!(cfg.deadline_ns, Some(BASE + 3_000_000_000));
            if calls == 1 {
                assert!(id.is_none() && cfg.acquisition.sysfs_name.is_none());
                assert_eq!(cfg.gaze_sensitivity, 0.007);
                assert_eq!(cfg.duration, Some(Duration::from_secs(3)));
                assert_eq!(cfg.acquisition.startup.deadline_ns, BASE + 2_000_000_000);
                time.set(time.get() + 125_000_000);
                GenerationReport {
                    frames_published: 11,
                    gaze_sensitivity: Some(0.4),
                    ..disconnected(true)
                }
            } else {
                assert_eq!(cfg.gaze_sensitivity, 0.4);
                let id = id.unwrap();
                assert_eq!(id.hid_port.as_deref(), Some("2-3.1"));
                assert_eq!(id.hid_serial.as_deref(), Some([0, 255, 65].as_slice()));
                assert_eq!(cfg.acquisition.sysfs_name.as_deref(), Some("2-3.4"));
                assert_eq!(
                    cfg.acquisition.startup.expected_serial.as_deref(),
                    Some("VIVE TEST")
                );
                assert_eq!(cfg.duration, Some(Duration::from_millis(1875)));
                assert_eq!(cfg.acquisition.startup.deadline_ns, BASE + 3_125_000_000);
                GenerationReport {
                    outcome: "duration",
                    error: None,
                    frames_published: 4,
                    shutdown_acknowledged: true,
                    ..disconnected(true)
                }
            }
        },
    );
    assert_eq!(
        (report.outcome, report.error.as_deref()),
        ("duration", None)
    );
    assert_eq!(
        (
            report.generations,
            report.reconnect_attempts,
            report.total_frames_published
        ),
        (2, 1, 15)
    );
    assert!(EyePublisher::new(&frame_dir).is_ok());
    assert!(!serde_json::to_string(&report)
        .unwrap()
        .contains("hid_serial"));
}

#[test]
fn refuses_unbound_or_uncertain_recovery_without_a_second_scan() {
    for cause in [
        "early",
        "frequency",
        "calibration",
        "calibration_session",
        "subscribe",
        "bad_serial",
        "partial_hid",
        "fatal",
        "once",
    ] {
        let tmp = Fixture::new();
        let cfg = tmp.config();
        let policy = if cause == "once" {
            RecoveryConfig::default()
        } else {
            learned(0)
        };
        let report = supervise(
            cfg,
            policy,
            &mut || Ok(BASE),
            &mut || false,
            |_| panic!("unexpected retry: {cause}"),
            |_, _, _, _, _| {
                let mut r = disconnected(cause != "early");
                match cause {
                    "frequency" => r.frequency_write_unconfirmed = true,
                    "calibration" => r.calibration_write_unconfirmed = true,
                    "calibration_session" => r.calibration_session_unresolved = true,
                    "subscribe" => r.subscription_unconfirmed = true,
                    "bad_serial" => r.unit_serial = Some("unit\0bad".into()),
                    "partial_hid" => r.hid_port = None,
                    "fatal" => r.outcome = "error",
                    _ => (),
                }
                r
            },
        );
        assert_eq!(
            (report.generations, report.reconnect_attempts),
            (1, 0),
            "{cause}: {report:?}"
        );
        assert!(report.error.is_some());
        if cause == "calibration_session" {
            assert!(report.error.as_ref().unwrap().contains("unresolved"));
        }
        if matches!(cause, "frequency" | "calibration" | "subscribe") {
            assert!(report.error.unwrap().contains("unconfirmed"), "{cause}");
        }
    }
}

#[test]
fn explicit_retries_absence_only_with_usb_scope_and_serial_and_obeys_the_limit() {
    let tmp = Fixture::new();
    let explicit = RecoveryConfig {
        mode: RecoveryMode::Explicit,
        ..learned(2)
    };
    for (port, serial) in [(None, None), (Some("2-3.4"), None), (None, Some("unit"))] {
        let mut cfg = tmp.config();
        cfg.acquisition.sysfs_name = port.map(str::to_owned);
        cfg.acquisition.startup.expected_serial = serial.map(str::to_owned);
        let report = supervise(
            cfg,
            explicit,
            &mut || Ok(BASE),
            &mut || false,
            |_| unreachable!(),
            |_, _, _, _, _| unreachable!(),
        );
        assert!(report.error.unwrap().contains("unit serial"));
        assert_eq!(report.generations, 0);
    }
    let mut cfg = tmp.config();
    cfg.acquisition.hub = Some("2-3".into());
    cfg.acquisition.startup.expected_serial = Some("test".into());
    let time = Cell::new(BASE);
    let report = supervise(
        cfg,
        explicit,
        &mut || Ok(time.get()),
        &mut || false,
        |d| time.set(time.get() + d.as_nanos() as u64),
        |attempt, id, _, _, _| {
            assert!(id.is_none());
            assert_eq!(attempt.acquisition.hub.as_deref(), Some("2-3"));
            assert_eq!(
                attempt.acquisition.startup.expected_serial.as_deref(),
                Some("test")
            );
            GenerationReport {
                outcome: "error",
                error: Some("USB absent".into()),
                usb_missing: true,
                ..Default::default()
            }
        },
    );
    assert_eq!(report.error.as_deref(), Some("USB absent"));
    assert_eq!((report.generations, report.reconnect_attempts), (3, 2));
}

#[test]
fn duration_or_signal_during_backoff_does_not_start_a_new_generation() {
    for interrupt in [false, true] {
        let tmp = Fixture::new();
        let mut cfg = tmp.config();
        cfg.duration = Some(Duration::from_millis(125));
        let time = Cell::new(BASE);
        let report = supervise(
            cfg,
            learned(0),
            &mut || Ok(time.get()),
            &mut || interrupt && time.get() > BASE,
            |d| time.set(time.get() + d.as_nanos() as u64),
            |_, _, _, _, _| disconnected(true),
        );
        assert_eq!(report.generations, 1);
        assert_eq!(report.stage, "reconnect_wait");
        if interrupt {
            assert_eq!((report.outcome, report.error), ("stopped", None));
            assert_eq!(time.get(), BASE + 100_000_000);
        } else {
            assert!(report.error.unwrap().contains("expired before recovery"));
            assert_eq!(time.get(), BASE + 125_000_000);
        }
    }
}
