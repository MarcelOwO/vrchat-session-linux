use super::{
    profile_cases::{prepare_settings, Directory},
    *,
};
use sranipal_core::advanced_frequency;
use std::fs;

fn rate_file(dir: &Directory) -> PathBuf {
    advanced_frequency::local_path(&dir.0, "unit").unwrap()
}
fn after_metadata(dir: &Directory) -> (Transport, WearableStartup<Transport>) {
    let (port, mut owner) = prepare_settings(CalibrationPolicy::Off, Some(dir.0.clone()));
    poll(&mut owner, &port, reply(5, 1490, vec![])).unwrap();
    (port, owner)
}
fn reach_frequency_step(dir: &Directory, through: u32) -> (Transport, WearableStartup<Transport>) {
    let (port, mut owner) = after_metadata(dir);
    for id in 6..through {
        assert_eq!(owner.next_request(), Some((id, frequency::QUERY)));
        poll(
            &mut owner,
            &port,
            reply(id, frequency::QUERY, rates(&[(1, 90), (2, 120)])),
        )
        .unwrap();
    }
    (port, owner)
}

#[test]
fn file_lookup_uses_identified_serial_and_checks_deadline_before_submission() {
    let dir = Directory::new();
    let foreign = advanced_frequency::local_path(&dir.0, "different").unwrap();
    advanced_frequency::save(&foreign, 90).unwrap();
    let (_, owner) = after_metadata(&dir);
    assert_eq!(owner.next_request(), Some((6, SUBSCRIBE)));
    assert_eq!(owner.frequency_status().outcome, "no_saved_rate");
    fs::write(rate_file(&dir), [0, 1, 2]).unwrap();
    let (_, owner) = after_metadata(&dir);
    assert_eq!(owner.next_request(), Some((6, SUBSCRIBE)));
    assert_eq!(owner.frequency_status().outcome, "invalid_saved_setting");

    advanced_frequency::save(&rate_file(&dir), 90).unwrap();
    for (after_read, query_sent) in [(4 * NS, true), (9 * NS, false)] {
        let (port, mut owner) = prepare_settings(CalibrationPolicy::Off, Some(dir.0.clone()));
        port.0.borrow_mut().input = Some(reply(5, 1490, vec![]));
        let mut times = [NS, NS, after_read].into_iter();
        let result = owner.poll(&mut || Ok(times.next().unwrap()), 9 * NS);
        assert_eq!(times.next(), None);
        if query_sent {
            result.unwrap();
            assert_eq!(owner.next_request(), Some((6, frequency::QUERY)));
            assert_eq!(port.0.borrow().writes.last().unwrap().1, 6.);
        } else {
            assert!(matches!(result, Err(StartupError::Deadline)));
            assert_eq!(port.0.borrow().writes.len(), 5);
        }
    }
}

#[test]
fn finish_calibration_before_reselecting_the_saved_rate_and_handing_off_gaze() {
    let dir = Directory::new();
    dir.save("unit", Some(7));
    advanced_frequency::save(&rate_file(&dir), 90).unwrap();
    let (port, mut owner) = prepare_settings(
        CalibrationPolicy::SavedProfile(dir.0.clone()),
        Some(dir.0.clone()),
    );
    let event = wrap(&inner(0x4e, 0, 3220, 0, scalar(3)));
    poll(&mut owner, &port, [event, reply(5, 1490, vec![])].concat()).unwrap();
    assert_eq!(owner.next_request(), Some((6, CALIBRATION_APPLY)));
    assert_eq!(owner.frequency_status().outcome, "pending");
    poll(&mut owner, &port, reply(6, CALIBRATION_APPLY, vec![])).unwrap();
    assert_eq!(owner.next_request(), Some((7, frequency::QUERY)));
    assert_eq!(owner.frequency_status().outcome, "checking_capability");
    let early = reply(8, frequency::QUERY, rates(&[(99, 90)]));
    let first = reply(7, frequency::QUERY, rates(&[(1, 90), (2, 120)]));
    poll(&mut owner, &port, [first, early].concat()).unwrap();
    assert_eq!(owner.frequency_status().outcome, "selecting_rate");
    poll(
        &mut owner,
        &port,
        reply(8, frequency::QUERY, rates(&[(4, 120), (5, 90), (6, 90)])),
    )
    .unwrap();
    assert_eq!(owner.next_request(), Some((9, frequency::SET)));
    assert_eq!(
        port.0.borrow().writes.last().unwrap().0.payload,
        rates(&[(5, 90)])[18..]
    );
    assert_eq!(owner.frequency_status().saved_hz, Some(90));
    assert_eq!(owner.frequency_status().selected_mode, Some(5));
    assert!(owner.frequency_status().write_unconfirmed);
    poll(&mut owner, &port, reply(9, frequency::SET, vec![])).unwrap();
    assert_eq!(owner.frequency_status().outcome, "applied");
    let data = wrap(&inner(0x53, 1, WEARABLE, 0, vec![]));
    let turn = poll(
        &mut owner,
        &port,
        [data.clone(), reply(10, SUBSCRIBE, vec![]), data].concat(),
    )
    .unwrap();
    assert!(turn.established);
    assert_eq!(
        (turn.startup_events.len(), turn.streaming_events.len()),
        (1, 1)
    );
    assert!(
        !owner
            .into_established()
            .unwrap()
            .frequency_write_unconfirmed
    );
}

#[test]
fn failures_and_unavailable_advertisements_resume_gaze_without_changing_the_saved_setting() {
    let dir = Directory::new();
    advanced_frequency::save(&rate_file(&dir), 90).unwrap();
    for (id, status, body, outcome, unconfirmed) in [
        (6, 7, vec![], "unavailable", false),
        (6, 0, rates(&[]), "unavailable", false),
        (6, 0, rates(&[(3, 90)]), "unavailable", false),
        (6, 0, vec![1], "invalid_advertisement", false),
        (7, 7, vec![], "unavailable", false),
        (7, 0, vec![], "invalid_advertisement", false),
        (7, 0, rates(&[(0, 90), (3, 90)]), "rate_unavailable", false),
        (7, 0, rates(&[(3, 120)]), "rate_unavailable", false),
        (8, 5, vec![3], "rejected", false),
        (8, 0, vec![5], "uncertain", true),
    ] {
        let (port, mut owner) = reach_frequency_step(&dir, id);
        let (actual, opcode) = owner.next_request().unwrap();
        assert_eq!(actual, id);
        poll(
            &mut owner,
            &port,
            wrap(&inner(0x52, id, opcode, status, body)),
        )
        .unwrap();
        assert_eq!(owner.frequency_status().outcome, outcome);
        assert_eq!(owner.frequency_status().write_unconfirmed, unconfirmed);
        assert_eq!(owner.next_request(), Some((id + 1, SUBSCRIBE)));
        poll(&mut owner, &port, reply(id + 1, SUBSCRIBE, vec![])).unwrap();
        assert_eq!(
            owner
                .into_established()
                .unwrap()
                .frequency_write_unconfirmed,
            unconfirmed
        );
        assert_eq!(
            advanced_frequency::load(&rate_file(&dir)).unwrap(),
            Some(90)
        );
    }
}

#[test]
fn expiration_finishes_the_usb_fragment_once_and_retains_uncertainty_only_after_set() {
    let dir = Directory::new();
    advanced_frequency::save(&rate_file(&dir), 90).unwrap();
    for id in [6, 7, 8] {
        let (port, mut owner) = reach_frequency_step(&dir, id);
        let (_, opcode) = owner.next_request().unwrap();
        let ack = reply(
            id,
            opcode,
            if opcode == frequency::QUERY {
                rates(&[(1, 90), (2, 120)])
            } else {
                vec![]
            },
        );
        poll(&mut owner, &port, ack[..5].to_vec()).unwrap();
        let event = wrap(&inner(0x4e, 7, 3020, 0, vec![]));
        let guessed = reply(id + 1, SUBSCRIBE, vec![]);
        port.0.borrow_mut().input = Some([&ack[5..], &event, &guessed].concat());
        let mut clocks = [2 * NS, 3 * NS].into_iter();
        let turn = owner
            .poll(&mut || Ok(clocks.next().unwrap()), 4 * NS)
            .unwrap();
        assert_eq!(turn.startup_events.len(), 1);
        assert!(!turn.established);
        assert_eq!(turn.response_event_index, None);
        assert_eq!(
            owner.frequency_status().outcome,
            if opcode == frequency::SET {
                "uncertain"
            } else {
                "query_timed_out"
            }
        );
        assert_eq!(owner.next_request(), Some((id + 1, SUBSCRIBE)));
        port.0.borrow_mut().input = Some([ack, reply(id + 1, SUBSCRIBE, vec![])].concat());
        assert!(owner.poll(&mut || Ok(4 * NS), 5 * NS).unwrap().established);
        assert_eq!(
            owner
                .into_established()
                .unwrap()
                .frequency_write_unconfirmed,
            opcode == frequency::SET
        );
        assert_eq!(
            port.0
                .borrow()
                .writes
                .iter()
                .filter(|(m, _)| m.words[3] == frequency::SET)
                .count(),
            usize::from(opcode == frequency::SET)
        );
    }
}

#[test]
fn an_interrupted_write_and_a_disconnect_preserve_uncertainty_after_transport_close() {
    let dir = Directory::new();
    advanced_frequency::save(&rate_file(&dir), 90).unwrap();
    for short in [true, false] {
        let id = if short { 7 } else { 8 };
        let (port, mut owner) = reach_frequency_step(&dir, id);
        if short {
            port.0.borrow_mut().short = true;
            let result = poll(
                &mut owner,
                &port,
                reply(7, frequency::QUERY, rates(&[(5, 90)])),
            );
            assert!(matches!(
                result,
                Err(StartupError::Request(RequestError::ShortWrite { .. }))
            ));
        } else {
            port.0.borrow_mut().lost = true;
            assert!(matches!(
                poll(&mut owner, &port, vec![]),
                Err(StartupError::Usb(_))
            ));
        }
        assert!(owner.frequency_status().write_unconfirmed);
        assert!(owner.poll(&mut || Ok(2 * NS), 3 * NS).is_err());
        let bus = port.0.borrow();
        assert_eq!(bus.closes, 1);
        assert_eq!(bus.writes.len(), 8);
    }
}

#[test]
fn a_mode_selected_at_the_overall_deadline_is_never_written() {
    let dir = Directory::new();
    advanced_frequency::save(&rate_file(&dir), 90).unwrap();
    let (port, mut owner) = reach_frequency_step(&dir, 7);
    let mut advertisement = vec![(5, 120); 4093];
    advertisement.push((4, 90));
    port.0.borrow_mut().input = Some(reply(7, frequency::QUERY, rates(&advertisement)));
    let mut clocks = [NS, 2 * NS, 9 * NS].into_iter();
    assert!(matches!(
        owner.poll(&mut || Ok(clocks.next().unwrap()), 9 * NS),
        Err(StartupError::Deadline)
    ));
    assert_eq!(owner.frequency_status().selected_mode, Some(4));
    assert!(!owner.frequency_status().write_unconfirmed);
    assert_eq!(port.0.borrow().writes.len(), 7);
}

#[test]
fn exhausted_request_ids_fail_before_the_rate_write() {
    let dir = Directory::new();
    advanced_frequency::save(&rate_file(&dir), 90).unwrap();
    let (port, mut owner) = reach_frequency_step(&dir, 7);
    // The last query has the last usable ID on a long-running channel.
    let mut broker = Broker::starting_at(1, std::num::NonZeroU32::MAX).unwrap();
    owner.pending = Some(broker.commit(u32::MAX, frequency::QUERY, 1., 2.).unwrap());
    owner.link.as_mut().unwrap().broker = broker;
    let result = poll(
        &mut owner,
        &port,
        reply(u32::MAX, frequency::QUERY, rates(&[(7, 90)])),
    );
    assert!(matches!(
        result,
        Err(StartupError::Request(RequestError::Broker(
            wire::broker::Error::Exhausted
        )))
    ));
    assert_eq!(owner.frequency_status().outcome, "not_submitted");
    assert!(!owner.frequency_status().write_unconfirmed);
    assert_eq!(port.0.borrow().writes.len(), 7);
}
