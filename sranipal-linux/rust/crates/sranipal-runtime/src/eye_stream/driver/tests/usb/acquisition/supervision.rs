//! Drive the native supervisor with a renumbered USB tracker. The external C
//! SDK client controls the timing of removal, replacement and frame reads.
use super::*;
use crate::{
    eye_device::run_reserved_generation,
    eye_supervisor::{supervise, RecoveryConfig, RecoveryMode},
};
use std::cell::Cell;

fn exchange(root: &Path, event: &str) {
    let consumed = root.join(format!("consumed-{event}"));
    fs::write(root.join(format!("ready-{event}")), b"").unwrap();
    let until = Instant::now() + Duration::from_secs(12);
    while !consumed.is_file() {
        assert!(Instant::now() < until, "reader timed out at {event}");
        std::thread::sleep(Duration::from_millis(2));
    }
}

fn queue_generation(kernel: &mut Tracker, root: &Path, first: u32, count: u32, mismatch: bool) {
    handshake(kernel);
    if mismatch {
        // The new occupant answers the unit-info query with a different
        // serial. A fourth bulk write would fail the simulated USB transcript.
        kernel.usb.writes.truncate(3);
        kernel.usb.fragments.truncate(2);
        let reply = Message {
            words: [0x52, 3, 0, 1420, 0],
            payload: [text(b"other"), text(b"model"), text(b"line"), text(b"fw")].concat(),
        }
        .encode()
        .unwrap();
        kernel
            .usb
            .fragments
            .push_back(wrap(&reply, 1, false).unwrap());
    } else {
        for seq in first..first + count {
            let sample = fs::read(root.join(format!("{seq}.usb"))).unwrap();
            let packet = wrap(&sample, 1, false).unwrap();
            if seq == first {
                kernel.usb.fragments.back_mut().unwrap().extend(packet);
            } else {
                kernel.usb.fragments.push_back(packet);
            }
        }
        if first == 73 {
            queue_request(&mut kernel.usb, 8, 1230, &0x505u32.to_le_bytes(), vec![]);
            kernel.usb.channel_controls.push_back((0x42, 0));
        }
    }
}

#[test]
#[ignore = "requires the external SDK consumer and private device inventory"]
fn reenumeration_for_external_reader() {
    let root = PathBuf::from(std::env::var_os("SRANIPAL_TEST_ACQUISITION_EXCHANGE").unwrap());
    let (mut config, first) = setup(&root, Fault::UnplugAfterInput);
    config.acquisition.startup.expected_serial = None;
    fs::write(
        config
            .acquisition
            .sysfs_root
            .join("bus/usb/devices/2-3.4/devnum"),
        b"7",
    )
    .unwrap();
    let clock = first.usb.clock_ns.unwrap();
    let mut now = || {
        let value = crate::monotonic_ns()?;
        clock.store(value, Ordering::Relaxed);
        Ok(value)
    };
    let mut stop = || root.join("stop").is_file();
    let policy = RecoveryConfig {
        mode: RecoveryMode::AfterStreaming,
        max_retries: 3,
        interval: Duration::from_millis(100),
    };
    let replacement = root.join("replacement").exists();
    let count: u32 = fs::read_to_string(root.join("samples-per-generation"))
        .unwrap()
        .parse()
        .unwrap();
    assert!(
        (1..=32).contains(&count),
        "generations must have distinct SDK sequences"
    );
    let attempts = Cell::new(0);
    let mut observed_wait = 0;
    let mut history = Vec::new();
    let report = supervise(
        config,
        policy,
        &mut now,
        &mut stop,
        |delay| {
            let attempt = attempts.get();
            if attempt != observed_wait {
                observed_wait = attempt;
                exchange(&root, &format!("gap-{attempt}"));
            }
            std::thread::sleep(delay);
        },
        |config, _identity, output, now, stop| {
            let attempt = attempts.get() + 1;
            attempts.set(attempt);
            assert!(attempt <= 3, "unexpected generation {attempt}");
            let mut kernel = Tracker {
                usb: Usb {
                    clock_ns: Some(clock.clone()),
                    ..Default::default()
                },
                fault: if attempt == 1 {
                    Fault::UnplugAfterInput
                } else {
                    Fault::None
                },
                audit: Default::default(),
            };
            let first = if attempt == 1 { 41 } else { 73 };
            if attempt != 2 {
                queue_generation(
                    &mut kernel,
                    &root,
                    first,
                    count,
                    attempt == 3 && replacement,
                );
            }
            let audit = kernel.audit.clone();
            let frame = config.frame_dir.join("eye.frame");
            let mut next = first;
            let report = run_reserved_generation(config, kernel, output, now, &mut || {
                if let Ok(mut file) = fs::File::open(&frame) {
                    let mut prefix = [0; 32];
                    file.read_exact(&mut prefix).unwrap();
                    let published = u32::from_le_bytes(prefix[28..].try_into().unwrap());
                    if published == next {
                        exchange(&root, &format!("gaze-{next}"));
                        next += 1;
                    }
                }
                stop()
            });
            let a = audit.lock().unwrap();
            history.push(serde_json::json!({
                "outcome": report.outcome,
                "usb_missing": report.usb_missing,
                "nodes": a.opens,
                "closes": a.closes,
                "requests": a.bulk_requests,
                "frames": report.frames_published,
            }));
            report
        },
    );
    fs::write(
        root.join("result.json"),
        serde_json::to_vec(&serde_json::json!({
            "report": report,
            "attempts": history,
        }))
        .unwrap(),
    )
    .unwrap();
}
