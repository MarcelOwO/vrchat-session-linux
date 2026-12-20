use super::*;
use crate::eye_startup::tests::rates;
use sranipal_core::advanced_frequency;

const NS: u64 = 1_000_000_000;

#[test]
fn queued_late_reply_at_expiry_is_reaped_without_wait_before_subscribing_once() {
    for (expire_at, late_reply, crosses) in [
        (6, true, false),
        (7, true, false),
        (8, true, false),
        (8, false, false),
        (6, true, true),
        (8, true, true),
        (8, false, true),
    ] {
        let dir = Directory::new();
        let path = advanced_frequency::local_path(&dir.0, "unit").unwrap();
        advanced_frequency::save(&path, 120).unwrap();
        let now = Arc::new(AtomicU64::new(NS));
        let calls = Arc::new(Mutex::new(Vec::new()));
        let timeouts = Arc::new(Mutex::new(Vec::new()));
        let mut kernel = Usb {
            clock_ns: Some(now.clone()),
            calls: calls.clone(),
            poll_timeouts_ms: Some(timeouts.clone()),
            channel_controls: [(0x41, 3), (0x42, 3)].into(),
            ..Usb::default()
        };
        queue_metadata(&mut kernel);
        for (index, op) in [1000, 1600, 1420, 1330, 1490].into_iter().enumerate() {
            expect_request(&mut kernel, index as u32 + 1, op, &[]);
        }
        let advertisement = rates(&[(3, 90), (5, 120)]);
        let mut late = Vec::new();
        for id in 6..=expire_at {
            let (op, body) = if id < 8 {
                expect_request(&mut kernel, id, 1670, &[]);
                (1670, advertisement.clone())
            } else {
                let mode_hz = [5u32, 120]
                    .into_iter()
                    .flat_map(u32::to_le_bytes)
                    .collect::<Vec<_>>();
                expect_request(&mut kernel, id, 1660, &mode_hz);
                (1660, vec![])
            };
            let response = reply(id, op, body);
            if id < expire_at {
                kernel.fragments.push_back(response);
            } else {
                late = response;
            }
        }
        let subscribe = expire_at + 1;
        let ack = reply(subscribe, 1220, vec![]);
        // A stale reply and a speculative ACK already queued before subscribe
        // cannot falsely establish the stream at the optional request deadline.
        if late_reply {
            kernel.fragments.push_back(late[..7].to_vec());
            kernel.fragments.push_back([&late[7..], &ack].concat());
        }
        let gaze = wrap(&gaze(41)[8..], 1 << 3, false).unwrap();
        kernel.receive_after_last_write = Some([ack, gaze].concat());
        let streams = [0x505u32, 0]
            .into_iter()
            .flat_map(u32::to_le_bytes)
            .collect::<Vec<_>>();
        expect_request(&mut kernel, subscribe, 1220, &streams);
        let mut device =
            Device::open(kernel, "/dev/bus/usb/001/002", Profile::Platform, None).unwrap();
        device.channel(3, true, 3.).unwrap();

        let mut owner = WearableStartup::start_with_settings(
            device,
            Broker::new(1).unwrap(),
            Framer::new(Mode::Platform(3)).unwrap(),
            StartupConfig {
                expected_serial: Some("unit".into()),
                discover_streams: false,
                wearable_fields: vec![],
                request_timeout: 1.,
                deadline_ns: 4 * NS,
            },
            NS,
            CalibrationPolicy::Off,
            Some(dir.0.clone()),
        )
        .unwrap();
        let mut clock = || Ok(now.load(Ordering::Relaxed));
        for _ in 0..(expire_at - u32::from(!late_reply)) {
            assert!(!owner.poll(&mut clock, 3 * NS).unwrap().established);
        }
        // At the deadline a nonblocking poll can reap a late reply, or
        // observe no reply and still allow the startup to subscribe.
        now.store(2 * NS, Ordering::Relaxed);
        let reaps = || {
            calls
                .lock()
                .unwrap()
                .iter()
                .filter(|&&op| op == abi::REAP)
                .count()
        };
        let previous = reaps();
        // When preempted between the first owner clock and usbfs' first
        // clock, the ordinary read returns None even with a ready completion.
        let mut enter_before_deadline = crosses;
        let turn = owner
            .poll(
                &mut || {
                    if std::mem::take(&mut enter_before_deadline) {
                        Ok(2 * NS - 1)
                    } else {
                        clock()
                    }
                },
                3 * NS,
            )
            .unwrap();
        assert_eq!(reaps(), previous + usize::from(late_reply));
        assert_eq!(timeouts.lock().unwrap().last(), Some(&0));
        assert!(!turn.established);
        assert_eq!(turn.response_event_index, None);
        assert_eq!(owner.next_request(), Some((subscribe, 1220)));
        assert_eq!(
            owner.frequency_status().outcome,
            if expire_at == 8 {
                "uncertain"
            } else {
                "query_timed_out"
            }
        );
        let turn = owner.poll(&mut clock, 3 * NS).unwrap();
        assert!(turn.established);
        assert_eq!(turn.streaming_events.len(), 1);
        let mut established = owner.into_established().unwrap();
        assert_eq!(established.frequency_write_unconfirmed, expire_at == 8);
        assert_eq!(established.broker.info(), (0, u64::from(subscribe) + 1, 0));
        established.transport.channel(3, false, 3.).unwrap();
        established.transport.close();
        assert_eq!(advanced_frequency::load(&path).unwrap(), Some(120));
        let history = calls.lock().unwrap();
        let count = |op| history.iter().filter(|&&n| n == op).count();
        assert_eq!(count(abi::BULK), subscribe as usize);
        assert_eq!(count(abi::DISCARD), 4);
        assert_eq!(count(abi::REAP), count(abi::SUBMIT));
        assert_eq!((count(abi::CLAIM), count(abi::RELEASE)), (1, 1));
    }
}

#[test]
fn expired_deadline_leaves_a_completed_urb_for_the_nonblocking_reader() {
    let timeouts = Arc::new(Mutex::new(Vec::new()));
    let kernel = Usb {
        poll_timeouts_ms: Some(timeouts.clone()),
        channel_controls: [(0x41, 3), (0x42, 3)].into(),
        fragments: [vec![1, 2, 3]].into(),
        ..Usb::default()
    };
    let mut device = Device::open(kernel, "/dev/bus/usb/001/002", Profile::Platform, None).unwrap();
    device.channel(3, true, 2.).unwrap();
    assert_eq!(device.read(1., None).unwrap(), None);
    assert!(timeouts.lock().unwrap().is_empty());
    assert_eq!(device.try_read_queued().unwrap(), Some(vec![1, 2, 3]));
    assert_eq!(device.try_read_queued().unwrap(), None);
    assert_eq!(*timeouts.lock().unwrap(), [0, 0]);
    device.channel(3, false, 2.).unwrap();
}
