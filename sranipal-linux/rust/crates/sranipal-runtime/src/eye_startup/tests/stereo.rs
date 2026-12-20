use super::*;

fn catalogue(ids: &[u32]) -> Vec<u8> {
    let descriptor = |value| {
        let mut data = scalar(value);
        data[0] = 5;
        data
    };
    let mut out = [
        descriptor(((ids.len() as u32 + 1) << 16) | 0x100),
        scalar(21),
    ]
    .concat();
    for id in ids {
        out.extend(
            [
                descriptor(0x41389),
                scalar(*id),
                text(b"stream"),
                text(b""),
                scalar(1),
            ]
            .concat(),
        );
    }
    out
}

fn image_startup() -> (Transport, WearableStartup<Transport>) {
    let transport = Transport::default();
    let mut owner = WearableStartup::start(
        transport.clone(),
        Broker::new(1).unwrap(),
        Framer::new(Mode::Platform(CH)).unwrap(),
        StartupConfig {
            discover_streams: false,
            ..config()
        },
        NS,
    )
    .unwrap();
    owner.request_camera_images().unwrap();
    (transport, owner)
}

fn offered(ids: &[u32]) -> (Transport, WearableStartup<Transport>) {
    let (transport, mut owner) = image_startup();
    for (i, (opcode, body)) in [
        (PROTOCOL, scalar(65544)),
        (ACCESS_STATE, [scalar(1), scalar(1001), scalar(1)].concat()),
        (
            1420,
            [text(b"unit"), text(b"model"), text(b"line"), text(b"fw")].concat(),
        ),
        (1330, properties()),
        (1490, vec![]),
        (1200, catalogue(ids)),
    ]
    .into_iter()
    .enumerate()
    {
        assert_eq!(owner.next_request(), Some((1 + i as u32, opcode)));
        poll(&mut owner, &transport, reply(1 + i as u32, opcode, body)).unwrap();
    }
    (transport, owner)
}

fn ids_and_opcodes(transport: &Transport) -> Vec<(u32, u32)> {
    transport
        .0
        .borrow()
        .writes
        .iter()
        .map(|(m, _)| (m.words[1], m.words[3]))
        .collect()
}

#[test]
fn advertised_image_needs_its_own_ack_and_hands_over_interleaved_packets_in_order() {
    let (transport, mut owner) = offered(&[WEARABLE, LIMITED_IMAGE]);
    assert_eq!(
        owner.image_subscription(),
        Some(ImageSubscription::Requested)
    );
    assert!(owner.request_camera_images().is_err());
    // A reply for the second request in the same USB read predates its submission.
    let wearable = poll(
        &mut owner,
        &transport,
        [reply(7, SUBSCRIBE, vec![]), reply(8, SUBSCRIBE, vec![])].concat(),
    )
    .unwrap();
    assert!(!wearable.established);
    assert_eq!(
        owner.image_subscription(),
        Some(ImageSubscription::Negotiating)
    );
    assert!(owner.subscription_unconfirmed());
    assert_eq!(owner.next_request(), Some((8, SUBSCRIBE)));
    let image = wrap(&inner(0x53, 22, LIMITED_IMAGE, 0, vec![7]));
    let bytes = [reply(8, SUBSCRIBE, vec![]), image].concat();
    let turn = poll(&mut owner, &transport, bytes[..7].to_vec()).unwrap();
    assert!(!turn.established);
    let turn = poll(&mut owner, &transport, bytes[7..].to_vec()).unwrap();
    assert_eq!(turn.streaming_events.len(), 1);
    assert_eq!(turn.streaming_events[0].message.words[3], LIMITED_IMAGE);
    assert!(turn.established);
    assert_eq!(owner.image_subscription(), Some(ImageSubscription::Active));
    assert!(!owner.subscription_unconfirmed());
    let ready = owner.into_established().unwrap();
    assert_eq!(ready.streams, [WEARABLE, LIMITED_IMAGE]);
    assert_eq!(
        ids_and_opcodes(&transport),
        [
            (1, 1000),
            (2, 1600),
            (3, 1420),
            (4, 1330),
            (5, 1490),
            (6, 1200),
            (7, 1220),
            (8, 1220)
        ]
    );
    let args = [LIMITED_IMAGE.to_le_bytes(), 0u32.to_le_bytes()].concat();
    assert_eq!(
        transport.0.borrow().writes[7].0.payload,
        control::command_payload(SUBSCRIBE, &args).unwrap()
    );
}

#[test]
fn unadvertised_or_unauthorized_images_keep_only_the_acknowledged_gaze() {
    // Historical stream 0x508 does not advertise the platform camera stream 0x50b.
    let (transport, mut owner) = offered(&[WEARABLE, 0x508]);
    assert_eq!(
        owner.image_subscription(),
        Some(ImageSubscription::Unavailable)
    );
    assert!(
        poll(&mut owner, &transport, reply(7, SUBSCRIBE, vec![]))
            .unwrap()
            .established
    );
    assert_eq!(owner.into_established().unwrap().streams, [WEARABLE]);
    assert_eq!(transport.0.borrow().writes.len(), 7);
    let status = PROTOCOL_UNAUTHORIZED;
    let (transport, mut owner) = offered(&[WEARABLE, LIMITED_IMAGE]);
    poll(&mut owner, &transport, reply(7, SUBSCRIBE, vec![])).unwrap();
    let denied = wrap(&inner(0x52, 8, SUBSCRIBE, status, vec![]));
    let gaze = wrap(&inner(0x53, 25, WEARABLE, 0, vec![42]));
    let turn = poll(&mut owner, &transport, [denied, gaze].concat()).unwrap();
    assert!(turn.established);
    assert_eq!(turn.streaming_events.len(), 1);
    assert_eq!(
        owner.image_subscription(),
        Some(ImageSubscription::Rejected { status })
    );
    assert_eq!(owner.into_established().unwrap().streams, [WEARABLE]);
    assert_eq!(transport.0.borrow().writes.len(), 8);
}

#[test]
fn terminal_image_refusal_propagates_the_matching_error_to_raw_startup_callers() {
    let (transport, mut owner) = offered(&[WEARABLE, LIMITED_IMAGE]);
    poll(&mut owner, &transport, reply(7, SUBSCRIBE, vec![])).unwrap();
    let rejection = wrap(&inner(0x52, 8, SUBSCRIBE, 0x20000502, vec![]));
    assert!(matches!(
        poll(&mut owner, &transport, rejection),
        Err(StartupError::Rejected {
            identity: 8,
            opcode: SUBSCRIBE,
            status: 0x20000502
        })
    ));
    assert_eq!(transport.0.borrow().closes, 1);
    assert!(!owner.subscription_unconfirmed());
    assert!(owner.into_established().is_err());
}

#[test]
fn canceled_or_expired_run_starts_no_image_request_after_wearable_ack() {
    for reason in ["stop", "duration"] {
        let (transport, mut owner) = offered(&[WEARABLE, LIMITED_IMAGE]);
        let now = if reason == "stop" {
            owner.finish_pending_subscription_only();
            NS
        } else {
            // Core supervisor allows an in-flight acknowledgement beyond duration.
            owner.set_subscription_reply_limit(11 * NS);
            owner.config.deadline_ns = 2 * NS;
            2 * NS
        };
        transport.0.borrow_mut().input = Some(reply(7, SUBSCRIBE, vec![]));
        assert!(owner.poll(&mut || Ok(now), now + NS).unwrap().established);
        assert_eq!(
            owner.image_subscription(),
            Some(ImageSubscription::Canceled)
        );
        assert_eq!(owner.into_established().unwrap().streams, [WEARABLE]);
        assert_eq!(transport.0.borrow().writes.len(), 7);
    }
}

#[test]
fn access_requirement_blocks_images_and_lost_image_ack_remains_uncertain() {
    let (transport, mut owner) = image_startup();
    poll(&mut owner, &transport, reply(1, 1000, scalar(65544))).unwrap();
    assert!(matches!(
        poll(
            &mut owner,
            &transport,
            reply(2, 1600, [scalar(1), scalar(1001), scalar(0)].concat())
        ),
        Err(StartupError::AccessRequired { feature_id: 1001 })
    ));
    assert_eq!(ids_and_opcodes(&transport), [(1, 1000), (2, 1600)]);
    for failure in [
        "timeout",
        "malformed-success",
        "malformed-error",
        "short-write",
    ] {
        let (transport, mut owner) = offered(&[WEARABLE, LIMITED_IMAGE]);
        transport.0.borrow_mut().short = failure == "short-write";
        let gaze = poll(&mut owner, &transport, reply(7, SUBSCRIBE, vec![]));
        let result = match failure {
            "short-write" => gaze,
            "timeout" => {
                gaze.unwrap();
                owner.poll(&mut || Ok(3 * NS), 4 * NS)
            }
            _ => {
                gaze.unwrap();
                let status = if failure == "malformed-error" {
                    0x20000505
                } else {
                    0
                };
                poll(
                    &mut owner,
                    &transport,
                    wrap(&inner(0x52, 8, SUBSCRIBE, status, vec![1])),
                )
            }
        };
        assert!(result.is_err(), "{failure}");
        assert!(owner.subscription_unconfirmed(), "{failure}");
        assert!(owner.into_established().is_err());
        assert_eq!(transport.0.borrow().writes.len(), 8);
        assert_eq!(transport.0.borrow().closes, 1);
    }
}
