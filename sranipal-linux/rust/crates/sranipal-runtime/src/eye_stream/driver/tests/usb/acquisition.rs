use super::*;
use crate::{
    eye_device::{run_generation, GenerationConfig, GenerationReport},
    eye_startup::tests::{properties, scalar, text},
    publication::EyePublisher,
};
use sranipal_core::{control, wire::platform_writes};
use std::{
    io::Read,
    path::Path,
    time::{Duration, Instant},
};

mod cadence;
mod calibration;
mod discovery_wait;
mod kernel;
mod parameters;
mod stereo;
mod stereo_reconnect;
mod subscribe_stop;
mod supervision;
mod termination;
mod wake;
use kernel::{Fault, Tracker};

fn setup(root: &Path, fault: Fault) -> (GenerationConfig, Tracker) {
    let sysfs = root.join("sys");
    for (name, devnum) in [("2-3.4", "19"), ("2-8.1", "12")] {
        let device = sysfs.join("bus/usb/devices").join(name);
        fs::create_dir_all(&device).unwrap();
        for (attr, value) in [
            ("idVendor", "2104"),
            ("idProduct", "020f"),
            ("busnum", "2"),
            ("devnum", devnum),
        ] {
            fs::write(device.join(attr), value).unwrap();
        }
    }
    let clock = crate::monotonic_ns().unwrap();
    let frequency = root.join("frequency");
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&frequency)
        .unwrap();
    let mut generation =
        GenerationConfig::wearable(root.join("frames"), sysfs, clock, Some(frequency)).unwrap();
    generation.acquisition.hub = Some("2-3".into());
    generation.acquisition.startup.expected_serial = Some("unit".into());
    let usb = Usb {
        clock_ns: Some(Arc::new(AtomicU64::new(clock))),
        ..Default::default()
    };
    (
        generation,
        Tracker {
            usb,
            fault,
            audit: Default::default(),
        },
    )
}

fn queue_request(usb: &mut Usb, id: u32, op: u32, args: &[u8], reply: Vec<u8>) {
    let raw = Message {
        words: [0x51, id, 0, op, 0],
        payload: control::command_payload(op, args).unwrap(),
    }
    .encode()
    .unwrap();
    usb.writes.extend(
        platform_writes(&raw, 0)
            .unwrap()
            .into_iter()
            .map(|w| (w, None)),
    );
    let raw = Message {
        words: [0x52, id, 0, op, 0],
        payload: reply,
    }
    .encode()
    .unwrap();
    usb.fragments.push_back(wrap(&raw, 1, false).unwrap());
}

fn handshake(kernel: &mut Tracker) {
    handshake_catalogue(kernel, false);
}

fn handshake_catalogue(kernel: &mut Tracker, image_advertised: bool) {
    handshake_metadata(kernel);
    if kernel.fault == Fault::AccessRequired {
        return;
    }
    let usb = &mut kernel.usb;
    queue_request(usb, 6, 1200, &[], stream_catalogue(image_advertised));
    queue_request(
        usb,
        7,
        1220,
        &[0x505u32.to_le_bytes(), 0u32.to_le_bytes()].concat(),
        vec![],
    );
}

fn handshake_metadata(kernel: &mut Tracker) {
    let usb = &mut kernel.usb;
    usb.channel_controls.push_back((0x41, 0));
    queue_request(usb, 1, 1000, &[], scalar(65544));
    let required = kernel.fault == Fault::AccessRequired;
    queue_request(
        usb,
        2,
        1600,
        &[],
        [scalar(1), scalar(99), scalar(u32::from(!required))].concat(),
    );
    if required {
        return;
    }
    queue_request(
        usb,
        3,
        1420,
        &[],
        [text(b"unit"), text(b"model"), text(b"line"), text(b"fw")].concat(),
    );
    queue_request(usb, 4, 1330, &[], properties());
    queue_request(usb, 5, 1490, &[], vec![]);
}

fn stream_catalogue(image_advertised: bool) -> Vec<u8> {
    let desc = |value| {
        let mut field = scalar(value);
        field[0] = 5;
        field
    };
    let mut catalogue = [
        desc(if image_advertised { 0x30100 } else { 0x20100 }),
        scalar(21),
        desc(0x41389),
        scalar(0x505),
        text(b"wearable"),
        text(b""),
        scalar(1),
    ]
    .concat();
    if image_advertised {
        catalogue.extend(
            [
                desc(0x41389),
                scalar(0x50b),
                text(b"limited-eye"),
                text(b""),
                scalar(1),
            ]
            .concat(),
        );
    }
    catalogue
}

fn checked_clock(usb: &Usb) -> impl FnMut() -> crate::Result<u64> {
    let clock = Arc::clone(usb.clock_ns.as_ref().unwrap());
    move || {
        let now = crate::monotonic_ns()?;
        clock.store(now, Ordering::Relaxed);
        Ok(now)
    }
}

fn frames(
    root: &Path,
    fault: Fault,
    samples: &[(u32, Vec<u8>)],
    mut read_frame: impl FnMut(usize),
) -> (GenerationReport, serde_json::Value) {
    assert!(!samples.is_empty());
    let (config, mut kernel) = setup(root, fault);
    handshake(&mut kernel);
    for (i, (_, msg)) in samples.iter().enumerate() {
        let packet = wrap(msg, 1, false).unwrap();
        if i == 0 {
            kernel.usb.fragments.back_mut().unwrap().extend(packet);
        } else {
            kernel.usb.fragments.push_back(packet);
        }
    }
    queue_request(&mut kernel.usb, 8, 1230, &0x505u32.to_le_bytes(), vec![]);
    kernel.usb.channel_controls.push_back((0x42, 0));
    let audit = kernel.audit.clone();
    let mut clock = checked_clock(&kernel.usb);
    let frame = config.frame_dir.join("eye.frame");
    let mut next = 0;
    let mut polls_without_frame = 0;
    let report = run_generation(config, kernel, &mut clock, &mut || {
        if next == samples.len() {
            return true;
        }
        polls_without_frame += 1;
        if polls_without_frame > 1000 {
            return true;
        }
        if let Ok(mut file) = fs::File::open(&frame) {
            let mut prefix = [0u8; 32];
            file.read_exact(&mut prefix).unwrap();
            assert_eq!(&prefix[..8], b"SRLINUX1");
            if u32::from_le_bytes(prefix[28..32].try_into().unwrap()) == samples[next].0 {
                read_frame(next);
                next += 1;
                polls_without_frame = 0;
            }
        }
        next == samples.len()
    });
    assert_eq!(report.outcome, "stopped", "{report:?}");
    assert_eq!(report.frames_published, samples.len() as u64);
    assert_eq!(next, samples.len());
    assert!(report.shutdown_acknowledged && !frame.exists());
    assert_eq!(report.topology.as_deref(), Some("2-3.4"));
    assert_eq!(report.unit_serial.as_deref(), Some("unit"));
    assert_eq!(report.channel, Some(0));
    assert_eq!(report.frequency_outcome, Some("no_saved_rate"));
    let a = audit.lock().unwrap();
    assert_eq!(a.opens, ["/dev/bus/usb/002/019"]);
    assert_eq!(a.closes, 1);
    assert_eq!(&a.operations[..2], &[abi::CONNECTION, abi::CLAIM]);
    assert_eq!(a.operations.last(), Some(&abi::RELEASE));
    assert_eq!(
        a.operations
            .iter()
            .filter(|&&op| op == abi::DISCARD)
            .count(),
        4
    );
    assert_eq!(
        a.operations.iter().filter(|&&op| op == abi::SUBMIT).count(),
        a.operations.iter().filter(|&&op| op == abi::REAP).count()
    );
    assert_eq!(
        &a.controls[..4],
        &[(0x41, 0x30), (0xc1, 0x30), (0xc1, 0x46), (0x41, 0x41)]
    );
    assert_eq!(a.controls.last(), Some(&(0x41, 0x42)));
    let clock_ops = &a.controls[4..a.controls.len() - 1];
    if fault == Fault::LegacyClock {
        assert_eq!(report.clock_method, Some("legacy"));
        assert!(!clock_ops.is_empty());
        assert!(clock_ops
            .chunks(2)
            .all(|pair| pair == [(0x41, 0x45), (0xc1, 0x45)]));
    } else {
        assert_eq!(report.clock_method, Some("ctrl1"));
        assert!(!clock_ops.is_empty() && clock_ops.iter().all(|&op| op == (0xc1, 0x46)));
    }
    let count = |op| {
        a.operations
            .iter()
            .filter(|&&observed| observed == op)
            .count()
    };
    let io = serde_json::json!({
        "opened_nodes": a.opens,
        "fd_closes": a.closes,
        "port_checks": count(abi::CONNECTION),
        "claims": count(abi::CLAIM),
        "releases": count(abi::RELEASE),
        "urb_submits": count(abi::SUBMIT),
        "urb_reaps": count(abi::REAP),
        "urb_discards": count(abi::DISCARD),
        "vendor_control_type_and_request": a.controls,
        "bulk_request_id_and_opcode": a.bulk_requests,
    });
    (report, io)
}

#[test]
fn ordinary_generation_publishes_and_closes_with_either_clock() {
    for fault in [Fault::None, Fault::LegacyClock] {
        let root = Directory::new();
        let data = [41, 42].map(|seq| (seq, gaze(seq)[8..].to_vec()));
        frames(&root.0, fault, &data, |_| ());
    }
}

#[test]
fn generation_summary_keeps_the_final_wearable_convergence_observation() {
    use crate::{eye_events::WearableConvergence, eye_stream::tests::convergence_sample};
    let root = Directory::new();
    let samples = [(41, 1), (42, 0), (43, 1)].map(|(sequence, flag)| {
        let p = convergence_sample(sequence, Some(flag), Some(819200));
        (sequence, p.message.encode().unwrap())
    });
    let (report, _) = frames(&root.0, Fault::None, &samples, |_| ());
    assert_eq!(
        report.wearable_convergence,
        Some(WearableConvergence {
            valid: true,
            value: 12.5,
            source_timestamp: 0x1_0000_0000 + 43,
        })
    );
}

#[test]
fn acquisition_refusals_release_only_claimed_resources() {
    for fault in [
        Fault::WrongPort,
        Fault::BusyClaim,
        Fault::InfoRefused,
        Fault::MalformedInfo,
        Fault::AccessRequired,
    ] {
        let root = Directory::new();
        let (config, mut kernel) = setup(&root.0, fault);
        if fault == Fault::AccessRequired {
            handshake(&mut kernel);
        }
        let audit = kernel.audit.clone();
        let mut clock = checked_clock(&kernel.usb);
        let frame_dir = config.frame_dir.clone();
        let report = run_generation(config, kernel, &mut clock, &mut || false);
        assert_eq!(report.outcome, "error", "{fault:?}: {report:?}");
        assert!(report.error.is_some() && !report.shutdown_acknowledged);
        assert_eq!(report.frames_published, 0);
        assert!(!frame_dir.join("eye.frame").exists());
        let _next_owner = EyePublisher::new(&frame_dir).unwrap();
        let a = audit.lock().unwrap();
        assert_eq!(a.opens, ["/dev/bus/usb/002/019"]);
        assert_eq!(a.closes, 1);
        let operations = &a.operations;
        let releases = operations.iter().filter(|&&op| op == abi::RELEASE).count();
        match fault {
            Fault::WrongPort => assert_eq!(operations, &[abi::CONNECTION]),
            Fault::BusyClaim => assert_eq!(operations, &[abi::CONNECTION, abi::CLAIM]),
            Fault::InfoRefused | Fault::MalformedInfo => {
                assert_eq!(
                    operations,
                    &[
                        abi::CONNECTION,
                        abi::CLAIM,
                        abi::CONTROL,
                        abi::CONTROL,
                        abi::RELEASE
                    ]
                );
                assert_eq!(a.controls, [(0x41, 0x30), (0xc1, 0x30)]);
            }
            Fault::AccessRequired => {
                assert_eq!(releases, 1);
                assert_eq!(operations.iter().filter(|&&op| op == abi::BULK).count(), 2);
                assert_eq!(
                    a.controls,
                    [(0x41, 0x30), (0xc1, 0x30), (0xc1, 0x46), (0x41, 0x41)]
                );
                assert!(report.error.unwrap().contains("requires authorization"));
            }
            _ => unreachable!(),
        }
    }
}

#[test]
fn busy_output_owner_prevents_opening_a_device() {
    let root = Directory::new();
    let (config, kernel) = setup(&root.0, Fault::None);
    let _owner = EyePublisher::new(&config.frame_dir).unwrap();
    let existing = config.frame_dir.join("eye.frame");
    fs::write(&existing, b"running producer").unwrap();
    let audit = kernel.audit.clone();
    let mut clock = checked_clock(&kernel.usb);
    let report = run_generation(config, kernel, &mut clock, &mut || false);
    assert_eq!(report.stage, "reserve_output");
    assert_eq!(report.outcome, "error");
    assert_eq!(fs::read(existing).unwrap(), b"running producer");
    assert!(audit.lock().unwrap().opens.is_empty());
}

#[test]
#[ignore = "launched by the offline Python SDK and module integration tests"]
fn published_frames_for_external_reader() {
    let root = PathBuf::from(
        std::env::var_os("SRANIPAL_TEST_ACQUISITION_EXCHANGE").expect("isolated fixture directory"),
    );
    let sequences: Vec<u32> =
        serde_json::from_slice(&fs::read(root.join("sequences.json")).unwrap()).unwrap();
    let samples: Vec<_> = sequences
        .into_iter()
        .enumerate()
        .map(|(i, seq)| (seq, fs::read(root.join(format!("{i}.usb"))).unwrap()))
        .collect();
    let fault = if root.join("legacy").exists() {
        Fault::LegacyClock
    } else {
        Fault::None
    };
    let (result, io) = frames(&root, fault, &samples, |index| {
        wait_for_external_reader(&root, index);
    });
    fs::write(
        root.join("result.json"),
        serde_json::to_vec(&result).unwrap(),
    )
    .unwrap();
    fs::write(root.join("usbfs.json"), serde_json::to_vec(&io).unwrap()).unwrap();
}

fn wait_for_external_reader(root: &Path, index: usize) {
    let consumed = root.join(format!("consumed-{index}"));
    fs::write(root.join(format!("ready-{index}")), b"").unwrap();
    let end = Instant::now() + Duration::from_secs(12);
    while !consumed.exists() {
        assert!(
            Instant::now() < end,
            "external reader timed out on frame {index}"
        );
        std::thread::sleep(Duration::from_millis(2));
    }
}
