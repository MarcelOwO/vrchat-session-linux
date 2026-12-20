use super::*;
use std::{
    fs,
    path::Path,
    sync::atomic::{AtomicU32, Ordering},
};

pub(super) struct Directory(pub(super) PathBuf);
impl Directory {
    pub(super) fn new() -> Self {
        static SEQUENCE: AtomicU32 = AtomicU32::new(0);
        let path = std::env::temp_dir().join(format!(
            "sr-start-profile-{}-{}",
            std::process::id(),
            SEQUENCE.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path).unwrap();
        Self(path)
    }

    pub(super) fn save(&self, serial: &str, profile_id: Option<u32>) {
        let record =
            Archive::new(serial.into(), b"saved coefficients".to_vec(), profile_id).unwrap();
        let path = profile_file::local_archive_path(&self.0, "unit");
        profile_file::save_archive(&path, &record.encode(), true).unwrap();
    }
}
impl Drop for Directory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn saved(dir: &Path) -> CalibrationPolicy {
    CalibrationPolicy::SavedProfile(dir.to_owned())
}
fn reference(dir: &Path) -> CalibrationPolicy {
    CalibrationPolicy::Reference(dir.to_owned())
}
fn prepare(policy: CalibrationPolicy) -> (Transport, WearableStartup<Transport>) {
    prepare_settings(policy, None)
}

pub(super) fn prepare_settings(
    policy: CalibrationPolicy,
    frequency: Option<PathBuf>,
) -> (Transport, WearableStartup<Transport>) {
    let transport = Transport::default();
    let mut owner = WearableStartup::start_with_settings(
        transport.clone(),
        Broker::new(1).unwrap(),
        Framer::new(Mode::Platform(CH)).unwrap(),
        StartupConfig {
            discover_streams: false,
            ..config()
        },
        NS,
        policy,
        frequency,
    )
    .unwrap();
    let unit = [text(b"unit"), text(b"model"), text(b"line"), text(b"fw")].concat();
    for (id, opcode, body) in [
        (1, PROTOCOL, scalar(65544)),
        (2, ACCESS_STATE, scalar(0).repeat(3)),
        (3, 1420, unit),
        (4, 1330, properties()),
    ] {
        poll(&mut owner, &transport, reply(id, opcode, body)).unwrap();
    }
    assert_eq!(owner.next_request(), Some((5, 1490)));
    (transport, owner)
}

fn notification(opcode: u32, body: Vec<u8>) -> Vec<u8> {
    wrap(&inner(0x4e, 51, opcode, 0, body))
}
fn profile_id(id: u32) -> Vec<u8> {
    notification(3220, scalar(id))
}
fn state(active: Option<bool>) -> Vec<u8> {
    let mut body = Vec::new();
    if let Some(flag) = active {
        let mut desc = scalar(0x22710);
        desc[0] = 5;
        body = [desc, scalar(8), text(if flag { b"true" } else { b"false" })].concat();
    }
    reply(5, 1490, body)
}

#[test]
fn policy_reads_only_a_matching_bound_file_and_preserves_missing_saved_profiles() {
    let dir = Directory::new();
    for id in [None, Some(0)] {
        if let Some(id) = id {
            dir.save("unit", Some(id));
        }
        let (transport, mut owner) = prepare(saved(&dir.0));
        poll(&mut owner, &transport, state(Some(true))).unwrap();
        assert_eq!(owner.next_request(), Some((6, SUBSCRIBE)));
        assert_eq!(owner.calibration_status().outcome, "preserved_device");
        assert!(!owner.calibration_status().write_pending);
    }
    for (serial, id) in [("other", Some(9)), ("unit", None)] {
        dir.save(serial, id);
        let (transport, mut owner) = prepare(saved(&dir.0));
        assert!(poll(
            &mut owner,
            &transport,
            [profile_id(3), state(None)].concat()
        )
        .is_err());
        assert_eq!(transport.0.borrow().writes.len(), 5);
        assert!(!owner.calibration_status().write_pending);
    }
    fs::write(profile_file::local_archive_path(&dir.0, "unit"), b"damaged").unwrap();
    let (transport, mut owner) = prepare(reference(&dir.0));
    assert!(matches!(
        poll(&mut owner, &transport, state(None)),
        Err(StartupError::Profile(_))
    ));
    let (transport, mut owner) = prepare(CalibrationPolicy::Off);
    poll(&mut owner, &transport, state(None)).unwrap();
    assert_eq!(owner.calibration_status().outcome, "disabled");
    assert_eq!(owner.next_request(), Some((6, SUBSCRIBE)));
}

#[test]
fn observed_id_is_ordered_and_an_apply_reply_in_its_own_triggering_transfer_is_stale() {
    let dir = Directory::new();
    dir.save("unit", Some(42));
    let (transport, mut owner) = prepare(saved(&dir.0));
    poll(&mut owner, &transport, state(None)).unwrap();
    assert_eq!(owner.next_request(), None);
    // Invalid event type, status and body do not change the observed ID.
    let ignored = [
        wrap(&inner(0x53, 0, 3220, 0, scalar(41))),
        wrap(&inner(0x4e, 0, 3220, 7, scalar(41))),
        notification(3220, vec![2]),
    ]
    .concat();
    poll(&mut owner, &transport, ignored).unwrap();
    assert_eq!(owner.next_request(), None);
    assert_eq!(owner.calibration_status().device_profile_id, None);
    let first = profile_id(3);
    poll(&mut owner, &transport, first[..5].to_vec()).unwrap();
    poll(
        &mut owner,
        &transport,
        [
            first[5..].to_vec(),
            reply(6, CALIBRATION_APPLY, vec![]),
            profile_id(3),
            profile_id(4),
        ]
        .concat(),
    )
    .unwrap();
    assert_eq!(owner.next_request(), Some((6, CALIBRATION_APPLY)));
    assert_eq!(
        transport.0.borrow().writes.last().unwrap().0.payload,
        control::command_payload(1110, b"saved coefficients").unwrap()
    );
    let status = owner.calibration_status();
    assert_eq!(
        (
            status.device_profile_id,
            status.profile_generation,
            status.startup_profile_generation
        ),
        (Some(4), 2, Some(1))
    );
    assert!(status.write_pending);
    poll(&mut owner, &transport, reply(6, CALIBRATION_APPLY, vec![])).unwrap();
    assert_eq!(owner.next_request(), Some((7, SUBSCRIBE)));
    assert_eq!(owner.calibration_status().outcome, "applied");
    assert!(!owner.calibration_status().write_pending);
    assert!(
        poll(&mut owner, &transport, reply(7, SUBSCRIBE, vec![]))
            .unwrap()
            .established
    );
    assert_eq!(transport.0.borrow().writes.len(), 7);
}

#[test]
fn query_and_notifications_override_one_another_in_arrival_order() {
    let dir = Directory::new();
    let (transport, mut owner) = prepare(reference(&dir.0));
    let reject = [notification(1040, vec![]), profile_id(1), state(None)].concat();
    assert!(poll(&mut owner, &transport, reject).is_err());
    assert_eq!(
        owner.calibration_status().device_calibration_active,
        Some(true)
    );
    assert!(!owner.calibration_status().write_pending);
    assert_eq!(transport.0.borrow().writes.len(), 5);
    for earlier in [
        [
            notification(1040, vec![]),
            profile_id(1),
            state(Some(false)),
        ]
        .concat(),
        [state(Some(true)), notification(1050, vec![]), profile_id(1)].concat(),
    ] {
        let (transport, mut owner) = prepare(reference(&dir.0));
        poll(&mut owner, &transport, earlier).unwrap();
        assert_eq!(
            owner.calibration_status().device_calibration_active,
            Some(false)
        );
        assert_eq!(owner.next_request(), Some((6, CALIBRATION_START)));
        assert_eq!(owner.calibration_status().outcome, "start_stop_pending");
        poll(&mut owner, &transport, reply(6, CALIBRATION_START, vec![])).unwrap();
        assert_eq!(owner.next_request(), Some((7, CALIBRATION_STOP)));
        assert!(owner.calibration_status().write_pending);
        poll(&mut owner, &transport, reply(7, CALIBRATION_STOP, vec![])).unwrap();
        assert_eq!(owner.calibration_status().outcome, "cleared");
        assert!(!owner.calibration_status().write_pending);
        assert_eq!(owner.next_request(), Some((8, SUBSCRIBE)));
    }
    let (transport, mut owner) = prepare(reference(&dir.0));
    poll(
        &mut owner,
        &transport,
        [state(Some(true)), profile_id(0)].concat(),
    )
    .unwrap();
    assert_eq!(owner.calibration_status().outcome, "unchanged");
    assert_eq!(owner.next_request(), Some((6, SUBSCRIBE)));
}

#[test]
fn missing_profile_notification_or_slow_file_lookup_cannot_cause_a_late_write() {
    let dir = Directory::new();
    let (transport, mut owner) = prepare(reference(&dir.0));
    poll(&mut owner, &transport, state(None)).unwrap();
    owner.poll(&mut || Ok(NS), 8 * NS).unwrap();
    assert_eq!(*transport.0.borrow().reads.last().unwrap(), 3.);
    transport.0.borrow_mut().input = Some(profile_id(1));
    let mut times = [2 * NS, 3 * NS].into_iter();
    let error = owner
        .poll(&mut || Ok(times.next().unwrap()), 8 * NS)
        .unwrap_err();
    assert!(error
        .to_string()
        .contains("No tracker calibration profile ID"));
    assert!(!owner.calibration_status().write_pending);
    assert_eq!(transport.0.borrow().writes.len(), 5);

    let (transport, mut owner) = prepare(reference(&dir.0));
    transport.0.borrow_mut().input = Some([profile_id(1), state(None)].concat());
    let mut times = [NS, NS, 9 * NS].into_iter();
    assert!(matches!(
        owner.poll(&mut || Ok(times.next().unwrap()), 9 * NS),
        Err(StartupError::Deadline)
    ));
    assert_eq!(transport.0.borrow().writes.len(), 5);
}

#[test]
fn same_read_profile_notification_uses_monotonic_time_after_file_lookup() {
    let dir = Directory::new();
    dir.save("unit", Some(42));
    let (transport, mut owner) = prepare(saved(&dir.0));
    transport.0.borrow_mut().input = Some([state(None), profile_id(1)].concat());
    // Read at t=1, finish the file lookup at t=4, dispatch the ID at t=5.
    // The apply's two-second timeout must still permit an ACK at t=6.5.
    let mut times = [NS, NS, 4 * NS, 5 * NS].into_iter();
    owner
        .poll(&mut || Ok(times.next().unwrap()), 9 * NS)
        .unwrap();
    assert_eq!(times.next(), None);
    assert_eq!(owner.next_request(), Some((6, CALIBRATION_APPLY)));
    assert_eq!(transport.0.borrow().writes.last().unwrap().1, 7.);
    transport.0.borrow_mut().input = Some(reply(6, CALIBRATION_APPLY, vec![]));
    owner.poll(&mut || Ok(6 * NS + NS / 2), 9 * NS).unwrap();
    assert_eq!(owner.calibration_status().outcome, "applied");
    assert_eq!(owner.next_request(), Some((7, SUBSCRIBE)));

    for (after_file, decision, expected) in [
        (4 * NS, 6 * NS, "No tracker calibration profile ID"),
        (8 * NS, 9 * NS, "eye startup deadline expired"),
    ] {
        let (transport, mut owner) = prepare(saved(&dir.0));
        transport.0.borrow_mut().input = Some([state(None), profile_id(1)].concat());
        let mut times = [NS, NS, after_file, decision].into_iter();
        let failure = owner
            .poll(&mut || Ok(times.next().unwrap()), 9 * NS)
            .unwrap_err();
        assert!(failure.to_string().contains(expected));
        assert!(!owner.calibration_status().write_pending);
        assert_eq!(owner.calibration_status().startup_profile_generation, None);
        assert_eq!(transport.0.borrow().writes.len(), 5);
        assert_eq!(transport.0.borrow().closes, 1);
    }
}

#[test]
fn distinguish_rejected_start_apply_and_stop_from_a_missing_write_reply() {
    let dir = Directory::new();
    for (failing_opcode, expected_uncertain) in [(1010, false), (1020, true), (1110, false)] {
        if failing_opcode == 1110 {
            dir.save("unit", Some(8));
        }
        let (transport, mut owner) = prepare(reference(&dir.0));
        poll(
            &mut owner,
            &transport,
            [profile_id(7), state(None)].concat(),
        )
        .unwrap();
        if failing_opcode == 1020 {
            poll(&mut owner, &transport, reply(6, 1010, vec![])).unwrap();
        }
        let (id, opcode) = owner.next_request().unwrap();
        assert_eq!(opcode, failing_opcode);
        let failure = wrap(&inner(0x52, id, opcode, 7, vec![]));
        let result = poll(&mut owner, &transport, failure);
        if opcode == 1110 {
            result.unwrap();
            assert_eq!(owner.next_request().unwrap().1, 1220);
        } else {
            assert!(matches!(
                result,
                Err(StartupError::Rejected { status: 7, .. })
            ));
        }
        assert_eq!(owner.calibration_status().rejection_status, Some(7));
        assert_eq!(owner.calibration_status().write_pending, expected_uncertain);
        assert_eq!(owner.calibration_status().outcome, "rejected");
    }
    for reason in [
        "disconnect",
        "malformed",
        "malformed refusal",
        "timeout",
        "short write",
    ] {
        let (transport, mut owner) = prepare(saved(&dir.0));
        let mut trigger = || {
            poll(
                &mut owner,
                &transport,
                [profile_id(7), state(None)].concat(),
            )
        };
        if reason == "short write" {
            transport.0.borrow_mut().short = true;
            trigger().unwrap_err();
        } else {
            trigger().unwrap();
            match reason {
                "disconnect" => {
                    transport.0.borrow_mut().lost = true;
                    poll(&mut owner, &transport, vec![]).unwrap_err();
                }
                "malformed" => {
                    poll(&mut owner, &transport, reply(6, 1110, vec![1])).unwrap_err();
                }
                "malformed refusal" => {
                    poll(
                        &mut owner,
                        &transport,
                        wrap(&inner(0x52, 6, 1110, 7, vec![1])),
                    )
                    .unwrap_err();
                }
                _ => {
                    owner.poll(&mut || Ok(3 * NS), 8 * NS).unwrap_err();
                }
            }
        }
        assert!(owner.calibration_status().write_pending, "{reason}");
        assert!(owner.poll(&mut || Ok(3 * NS), 8 * NS).is_err());
        assert_eq!(transport.0.borrow().writes.len(), 6);
        assert_eq!(transport.0.borrow().closes, 1);
    }
}
