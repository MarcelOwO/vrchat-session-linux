use super::*;
mod frequency;
use crate::eye_startup::{
    tests::{properties, reply, scalar, text},
    CalibrationPolicy, StartupConfig, StartupError, WearableStartup,
};
use sranipal_core::{
    calibration::{profile::Archive, profile_file},
    control,
    wire::{platform_writes, Framer},
};

fn queue_metadata(kernel: &mut Usb) {
    // Each value is echoed to the host through a completed queued IN URB.
    let unit = [text(b"unit"), text(b"model"), text(b"line"), text(b"fw")].concat();
    for (id, op, body) in [
        (1, 1000, scalar(65544)),
        (2, 1600, [scalar(1), scalar(99), scalar(1)].concat()),
        (3, 1420, unit),
        (4, 1330, properties()),
        (5, 1490, vec![]),
    ] {
        kernel.fragments.push_back(reply(id, op, body));
    }
}

fn expect_request(kernel: &mut Usb, id: u32, op: u32, args: &[u8]) -> usize {
    let request = Message {
        words: [0x51, id, 0, op, 0],
        payload: control::command_payload(op, args).unwrap(),
    }
    .encode()
    .unwrap();
    let transfers = platform_writes(&request, 3).unwrap();
    let count = transfers.len();
    kernel
        .writes
        .extend(transfers.into_iter().map(|w| (w, None)));
    count
}

fn queue_profile(kernel: &mut Usb, dir: &Directory) -> usize {
    let profile = Archive::new("unit".into(), vec![0xab; 5000], Some(42)).unwrap();
    let path = profile_file::local_archive_path(&dir.0, "unit");
    profile_file::save_archive(&path, &profile.encode(), false).unwrap();
    let note = Message {
        words: [0x4e, 0, 0, 3220, 0],
        payload: scalar(11),
    }
    .encode()
    .unwrap();
    kernel
        .fragments
        .push_back(wrap(&note, 1 << 3, false).unwrap());
    let chunks = expect_request(kernel, 6, 1110, profile.blob());
    assert_eq!(chunks, 2);
    chunks
}

#[test]
fn same_platform_transport_and_broker_drive_startup_stream_and_acknowledged_close() {
    let dir = Directory::new();
    let calls = Arc::new(Mutex::new(Vec::new()));
    let mut kernel = Usb {
        channel_controls: [(0x41, 3), (0x42, 3)].into(),
        calls: calls.clone(),
        ..Usb::default()
    };
    queue_metadata(&mut kernel);
    for (i, op) in [1000, 1600, 1420, 1330, 1490].into_iter().enumerate() {
        expect_request(&mut kernel, i as u32 + 1, op, &[]);
    }
    let chunks = queue_profile(&mut kernel, &dir);
    kernel.fragments.push_back(reply(6, 1110, vec![]));
    let sequence = |n| wrap(&gaze(n)[8..], 1 << 3, false).unwrap();
    let second = sequence(42);
    let rate = |q16: u32| {
        let mut payload = scalar(q16);
        payload[0] = 3;
        let notice = Message {
            words: [0x4e, 0, 0, 1640, 0],
            payload,
        };
        wrap(&notice.encode().unwrap(), 1 << 3, false).unwrap()
    };
    kernel.fragments.extend([
        [
            rate(90 << 16),
            reply(7, 1220, vec![]),
            rate(120 << 16),
            sequence(41),
            second[..12].to_vec(),
        ]
        .concat(),
        second[12..].to_vec(),
        reply(8, 1230, vec![]),
    ]);
    let subscribe: Vec<_> = [0x505u32, 0]
        .into_iter()
        .flat_map(u32::to_le_bytes)
        .collect();
    expect_request(&mut kernel, 7, 1220, &subscribe);
    expect_request(&mut kernel, 8, 1230, &0x505u32.to_le_bytes());
    let mode = Mode::Platform(3);
    let mut device = Device::open(kernel, "/dev/bus/usb/001/002", Profile::Platform, None).unwrap();
    device.channel(3, true, 2.).unwrap();
    let start = 1_000_000_000;
    let end = 2 * start;
    let mut clock = || Ok(start);
    let config_start = StartupConfig {
        expected_serial: Some("unit".to_string()),
        discover_streams: false,
        wearable_fields: vec![],
        request_timeout: 1.,
        deadline_ns: end,
    };
    let mut startup = WearableStartup::start_with_calibration(
        device,
        Broker::new(4).unwrap(),
        Framer::new(mode).unwrap(),
        config_start,
        start,
        CalibrationPolicy::SavedProfile(dir.0.clone()),
    )
    .unwrap();
    for _ in 0..7 {
        assert!(!startup.poll(&mut clock, end).unwrap().established);
    }
    let handoff = startup.poll(&mut clock, end).unwrap();
    assert!(handoff.established);
    assert_eq!(startup.calibration_status().outcome, "applied");
    assert!(!startup.calibration_status().write_pending);
    assert_eq!(handoff.streaming_events.len(), 2);
    assert_eq!(startup.reported_frequency().hz, Some(90.));
    let mut ready = startup.into_established().unwrap();
    assert_eq!(ready.broker.info(), (0, 8, 0));
    let settings = StreamConfig {
        mode,
        allow_partial: true,
        ..dir.config()
    };
    let stream = EyeStream::from_established(
        settings,
        &dir.0,
        None,
        &ready.streams,
        ready.framer,
        Default::default(),
    )
    .unwrap()
    .with_startup_frequency(ready.reported_frequency);
    assert_eq!(stream.reported_frequency().hz, Some(90.));
    let mut driver =
        EyeDriver::from_startup(stream, ClockMethod::Ctrl1, 2., 2, handoff.streaming_events)
            .unwrap();
    let first = driver
        .step(&mut ready.transport, &mut clock, end, None)
        .unwrap();
    assert!(!first.polled);
    assert_eq!(first.sequences, [41]);
    assert_eq!(driver.stream().reported_frequency().hz, Some(120.));
    assert_eq!(first.controls.len(), 1);
    let next = driver
        .step(&mut ready.transport, &mut clock, end, None)
        .unwrap();
    assert!(next.polled);
    assert_eq!(next.sequences, [42]);
    let frame = dir.0.join("eye.frame");
    assert!(frame.is_file());
    let mut stop = driver
        .start_shutdown(
            &mut ready.transport,
            &mut ready.broker,
            ShutdownConfig {
                outgoing: mode,
                ..config()
            },
            start,
            None,
        )
        .unwrap();
    assert!(stop.poll(&mut clock, end).unwrap());
    drop(stop);
    assert!(!ready.transport.is_open());
    assert_eq!(ready.broker.info(), (1, 9, 0));
    assert!(!frame.exists());
    let history = calls.lock().unwrap();
    let count = |op| history.iter().filter(|&&n| n == op).count();
    assert_eq!((count(abi::CLAIM), count(abi::RELEASE)), (1, 1));
    assert_eq!(count(abi::BULK), 7 + chunks);
    assert_eq!(count(abi::CONTROL), 3); // open, tracker clock, close
    assert_eq!(count(abi::DISCARD), 4);
    assert_eq!(count(abi::REAP), count(abi::SUBMIT));
}

#[test]
fn device_closes_after_short_or_unacknowledged_profile_upload_without_retry() {
    for short in [true, false] {
        let dir = Directory::new();
        let calls = Arc::new(Mutex::new(Vec::new()));
        let mut kernel = Usb {
            channel_controls: [(0x41, 3)].into(),
            calls: calls.clone(),
            ..Usb::default()
        };
        queue_metadata(&mut kernel);
        for (i, op) in [1000, 1600, 1420, 1330, 1490].into_iter().enumerate() {
            expect_request(&mut kernel, i as u32 + 1, op, &[]);
        }
        let chunks = queue_profile(&mut kernel, &dir);
        if short {
            let last = kernel.writes.back_mut().unwrap();
            last.1 = Some(last.0.len() - 1);
        }
        let mut device =
            Device::open(kernel, "/dev/bus/usb/001/002", Profile::Platform, None).unwrap();
        device.channel(3, true, 2.).unwrap();
        let config = StartupConfig {
            expected_serial: Some("unit".into()),
            discover_streams: false,
            wearable_fields: vec![],
            request_timeout: 1.,
            deadline_ns: 3_000_000_000,
        };
        let mut owner = WearableStartup::start_with_calibration(
            device,
            Broker::new(4).unwrap(),
            Framer::new(Mode::Platform(3)).unwrap(),
            config,
            1_000_000_000,
            CalibrationPolicy::SavedProfile(dir.0.clone()),
        )
        .unwrap();
        let mut clock = || Ok(1_000_000_000);
        for _ in 0..5 {
            owner.poll(&mut clock, 2_000_000_000).unwrap();
        }
        assert_eq!(owner.next_request(), None);
        let upload = owner.poll(&mut clock, 2_000_000_000);
        if short {
            assert!(matches!(upload, Err(StartupError::Request(_))));
        } else {
            assert!(upload.is_ok());
            assert_eq!(owner.next_request(), Some((6, 1110)));
            assert!(matches!(
                owner.poll(&mut || Ok(2_000_000_000), 3_000_000_000),
                Err(StartupError::Timeout {
                    identity: 6,
                    opcode: 1110
                })
            ));
        }
        assert!(owner.calibration_status().write_pending);
        assert_eq!(owner.calibration_status().outcome, "apply_pending");
        assert!(owner.poll(&mut clock, 3_000_000_000).is_err());
        assert!(!dir.0.join("eye.frame").exists());
        let history = calls.lock().unwrap();
        let count = |op| history.iter().filter(|&&n| n == op).count();
        assert_eq!((count(abi::CLAIM), count(abi::RELEASE)), (1, 1));
        assert_eq!(count(abi::BULK), 5 + chunks);
        // On an unconfirmed write, close the descriptor directly. Its four
        // outstanding IN URBs retire without a second control exchange.
        assert_eq!(count(abi::CONTROL), 1);
        assert_eq!(count(abi::DISCARD), 0);
        assert_eq!(count(abi::REAP) + 4, count(abi::SUBMIT));
    }
}
