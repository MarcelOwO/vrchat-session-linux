use super::*;
use payload::Value;

fn typed(tag: u8, bytes: &[u8]) -> Vec<u8> {
    let mut out = vec![tag];
    out.extend((bytes.len() as u32).to_be_bytes());
    out.extend(bytes);
    out
}

fn word(tag: u8, n: u32) -> Vec<u8> {
    typed(tag, &n.to_be_bytes())
}

fn event(opcode: u32, fields: &[(u32, Vec<u8>)]) -> Message {
    let mut payload = word(5, (fields.len() as u32) << 16 | 0xbb8);
    for (id, data) in fields {
        payload.extend(word(5, 0x20bb9));
        payload.extend(word(2, *id));
        payload.extend(data);
    }
    Message {
        words: [0x53, 0, 0, opcode, 0],
        payload,
    }
}

fn wearable(sequence: u32) -> Message {
    event(
        0x505,
        &[
            (1, typed(6, &1000u64.to_be_bytes())),
            (15, word(2, sequence)),
            (6, word(3, 3 << 16)),
        ],
    )
}

fn image(eye: u32, sequence: u32) -> Message {
    let mut region = word(5, 0x20100);
    region.extend(word(2, 0));
    region.extend(word(5, 0x932c8));
    region.extend(word(2, eye));
    region.extend(word(3, 0));
    region.extend(word(3, 0));
    for v in [0, 0, 200, 200, 200, 0] {
        region.extend(word(2, v));
    }
    let mut blob = 40_000u32.to_be_bytes().to_vec();
    for row in 0..200 {
        blob.extend(std::iter::repeat_n(row as u8 + eye as u8, 200));
    }
    event(
        if eye == 0 { 0x508 } else { 0x50b },
        &[
            (1, typed(6, &0u64.to_be_bytes())),
            (2, word(2, 8)),
            (4, word(2, sequence)),
            (8, region),
            (15, typed(0x15, &blob)),
        ],
    )
}

fn assert_packed(sample: &Associated) {
    let rows = sample.pixels.as_ref().unwrap();
    assert_eq!(rows.len(), 20_000);
    for (i, row) in rows.as_chunks::<200>().0.iter().enumerate() {
        assert_eq!(row[..100], [2 * i as u8; 100]);
        assert_eq!(row[100..], [2 * i as u8 + 1; 100]);
    }
}

#[test]
fn htc_and_latest_reuse_stereo_without_implying_matching_ids() {
    for policy in [Association::HtcBuffer, Association::LatestImage] {
        let mut events = EyeEvents::new(policy, true);
        let start = events.feed_message(&wearable(2), 0).unwrap();
        if policy == Association::HtcBuffer {
            assert_eq!(start.unwrap().pixels.as_deref().unwrap(), &[0; 20_000]);
        } else {
            assert!(start.is_none());
        }
        // Eye 1 arrives first. The sequence gate allows a consecutive ID
        // when its partner is pending. Packing follows eye ID, not arrival.
        assert!(events.feed_message(&image(1, 2), 0).unwrap().is_none());
        assert!(events.feed_message(&image(0, 3), 0).unwrap().is_none());
        for sequence in [4, 5] {
            let sample = events
                .feed_message(&wearable(sequence), -1)
                .unwrap()
                .unwrap();
            assert_eq!(sample.sequence, sequence as i32);
            assert_eq!(sample.timestamp, 0);
            assert_packed(&sample);
        }
    }
}

#[test]
fn matching_retains_measurement_clock_handles_both_orders_and_suppresses_duplicates() {
    let mut events = EyeEvents::new(Association::MatchingFrameId, true);
    assert!(events.feed_message(&wearable(2), 2000).unwrap().is_none());
    assert!(events.feed_message(&image(0, 2), 0).unwrap().is_none());
    assert!(events.feed_message(&image(1, 3), 0).unwrap().is_none());
    assert_eq!(events.stats().mismatched_image_pairs, 1);
    assert!(events.feed_message(&image(0, 2), -1000).unwrap().is_none());
    let sample = events.feed_message(&image(1, 2), -1000).unwrap().unwrap();
    assert_eq!((sample.sequence, sample.timestamp), (2, 3));
    assert_packed(&sample);
    for msg in [
        wearable(2),
        image(1, 2),
        image(0, 2),
        image(0, 4),
        image(1, 4),
    ] {
        assert!(events.feed_message(&msg, 0).unwrap().is_none());
    }
    let sample = events.feed_message(&wearable(4), 7000).unwrap().unwrap();
    assert_eq!((sample.sequence, sample.timestamp), (4, 8));
    assert_packed(&sample);
}

#[test]
fn matching_evicts_old_samples_and_refreshes_replaced_keys() {
    let mut events = EyeEvents::new(Association::MatchingFrameId, true);
    for sequence in 2..18 {
        assert!(events
            .feed_message(&wearable(sequence), 0)
            .unwrap()
            .is_none());
    }
    assert!(events.feed_message(&wearable(2), 10_000).unwrap().is_none());
    assert!(events.feed_message(&wearable(18), 0).unwrap().is_none());
    for msg in [image(0, 3), image(1, 3), image(0, 2)] {
        assert!(events.feed_message(&msg, 0).unwrap().is_none());
    }
    assert_eq!(
        events
            .feed_message(&image(1, 2), 0)
            .unwrap()
            .unwrap()
            .timestamp,
        11
    );
}

#[test]
fn partial_fields_missing_clock_recoverable_packets_and_wrapping() {
    let mut events = EyeEvents::new(Association::WearableOnly, true);
    let no_clock = event(0x505, &[(1, typed(6, &0u64.to_be_bytes()))]);
    let invalid_image = event(0x508, &[]);
    assert!(events.feed_message(&invalid_image, 0).unwrap().is_none());
    assert_eq!(events.stats().rejected_image_events, 0);
    assert!(events.feed_message(&no_clock, 0).unwrap().is_none());
    assert_eq!(events.stats().rejected_wearable_samples, 1);
    let encoded = wearable(u32::MAX).encode().unwrap();
    let sample = events.feed(&encoded, -1001).unwrap().unwrap();
    assert_eq!((sample.sequence, sample.timestamp), (-1, 4_294_967));
    assert_eq!(sample.verbose[0], 4);
    assert_eq!(sample.verbose[48], 0);
    assert_eq!(sample.verbose[96], 0);
    assert_eq!(sample.verbose[32..36], 3f32.to_le_bytes());
    assert!(sample.pixels.is_none());
    let mut strict = EyeEvents::new(Association::HtcBuffer, false);
    assert!(strict.feed_message(&invalid_image, 0).unwrap().is_none());
    assert_eq!(strict.stats().rejected_image_events, 1);
    assert!(strict.feed(&encoded, -1001).unwrap().is_none());
    assert_eq!(strict.stats().rejected_wearable_samples, 1);
}

#[test]
fn full_measurement_requires_clock_feedback_and_verbose_fields_only() {
    let mut fields: Vec<Field> = (1..=21)
        .chain([26, 27])
        .map(|id| Field {
            id,
            value: match id {
                1 => Value::U64(15_000),
                2 | 4 | 8 | 10 | 18 | 20 => Value::Vec3([1., 2., 3.]),
                16 | 17 => Value::Vec2([0.4, 0.6]),
                6 | 7 | 12 | 13 => Value::Scalar(0.5),
                15 => Value::U32(19),
                _ => Value::U32(1),
            },
        })
        .collect();
    // The intermediate adapter uses the last occurrence of a repeated field.
    fields.push(Field {
        id: 15,
        value: Value::U32(20),
    });
    let sample = measurement(&fields, 5000, false).unwrap();
    assert_eq!((sample.sequence, sample.timestamp), (20, 20));
    assert_eq!(
        (sample.verbose[0], sample.verbose[48], sample.verbose[96]),
        (31, 31, 3)
    );
    assert_eq!(sample.verbose[152..156], 2i32.to_le_bytes());
    assert_eq!(sample.verbose[160..164], 4i32.to_le_bytes());
    assert_eq!(sample, measurement(&fields, 5000, true).unwrap());
    for missing in (1..=21).chain([26, 27]) {
        let reduced: Vec<_> = fields.iter().filter(|f| f.id != missing).cloned().collect();
        assert!(measurement(&reduced, 0, false).is_none());
        assert_eq!(
            measurement(&reduced, 0, true).is_some(),
            !matches!(missing, 1 | 15)
        );
    }
}

#[test]
fn framing_and_status_failures_close_the_session_while_other_messages_are_ignored() {
    let mut events = EyeEvents::new(Association::MatchingFrameId, true);
    let mut msg = wearable(2);
    msg.words[0] = 0x52;
    msg.words[4] = 4;
    assert!(events.feed_message(&msg, 0).unwrap().is_none());
    msg.words[0] = 0x53;
    msg.words[3] = 0x50a;
    assert!(events.feed_message(&msg, 0).unwrap().is_none());
    msg.words[3] = 0x505;
    assert!(events.feed_message(&msg, 0).is_err());
    assert!(matches!(
        events.feed_message(&wearable(2), 0),
        Err(Error::Closed)
    ));
    let mut events = EyeEvents::new(Association::MatchingFrameId, true);
    assert!(events.feed_message(&wearable(2), 0).unwrap().is_none());
    assert!(events.feed(&[0; 23], 0).is_err());
    assert!(events.measurements.is_empty());
    events.close();
    assert!(matches!(events.feed(&[], 0), Err(Error::Closed)));
}

#[test]
fn latest_wearable_calibration_uses_supplied_pupils_even_without_image_publication() {
    fn position(y: f32) -> Vec<u8> {
        let mut v = word(5, 0x21f40);
        v.extend(typed(4, &0i64.to_be_bytes()));
        let fixed = (f64::from(y) * (1i64 << 42) as f64) as i64;
        v.extend(typed(4, &fixed.to_be_bytes()));
        v
    }
    let mut events = EyeEvents::new(Association::MatchingFrameId, true);
    assert!(matches!(
        events.is_user_calibration_needed(),
        Err(Error::Invalid("no eye measurement is available"))
    ));
    for (left, right, expected) in [
        (None, None, None),
        (Some(0.5), None, Some(false)),
        (None, Some(0.5), Some(false)),
        (Some(0.35), None, None),
        (None, Some(0.65), None),
        (Some(0.35), Some(0.65), Some(true)),
        (Some(0.35_f32.next_up()), Some(0.65), Some(false)),
        (Some(0.35), Some(0.65_f32.next_down()), Some(false)),
    ] {
        let mut fields = vec![(1, typed(6, &0u64.to_be_bytes())), (15, word(2, 2))];
        if let Some(y) = left {
            fields.push((16, position(y)));
        }
        if let Some(y) = right {
            fields.push((17, position(y)));
        }
        assert!(events
            .feed_message(&event(0x505, &fields), 0)
            .unwrap()
            .is_none());
        match expected {
            None => assert!(matches!(
                events.is_user_calibration_needed(),
                Err(Error::Invalid(
                    "pupil positions are incomplete; calibration status is unknown"
                ))
            )),
            Some(value) => assert_eq!(events.is_user_calibration_needed().unwrap(), value),
        }
    }
    assert!(events
        .feed_message(&event(0x505, &[]), 0)
        .unwrap()
        .is_none());
    assert!(!events.is_user_calibration_needed().unwrap());
    events.close();
    assert!(matches!(
        events.is_user_calibration_needed(),
        Err(Error::Closed)
    ));
}

#[test]
fn foveated_events_retain_last_callback_across_rejection_without_publishing_gaze() {
    let mut events = EyeEvents::new(Association::WearableOnly, true);
    assert!(events.latest_foveated_record().is_none());
    let mut v = word(5, 0x31f42);
    for n in [1, 2, 3] {
        v.extend(word(3, n << 16));
    }
    let fields = [
        (1, typed(6, &0x0102_0304_0506_0708u64.to_be_bytes())),
        (2, word(2, 2)),
        (3, v.clone()),
        (5, v),
        (6, word(3, 1 << 15)),
    ];
    assert!(events
        .feed_message(&event(0x509, &fields), 0)
        .unwrap()
        .is_none());
    let record = *events.latest_foveated_record().unwrap();
    assert_eq!(record[..8], 0x0102_0304_0506_0708u64.to_le_bytes());
    assert_eq!(record[8..12], 2u32.to_le_bytes());
    assert_eq!(record[12..36], [0; 24]);
    for (word, expected) in record[36..]
        .as_chunks::<4>()
        .0
        .iter()
        .zip([1f32, 2., 3., 0.5])
    {
        assert_eq!(*word, expected.to_le_bytes());
    }
    assert_eq!(events.stats().foveated_samples, 1);
    let bad = event(0x509, &[(1, word(2, 42))]);
    assert!(events.feed_message(&bad, 0).unwrap().is_none());
    assert_eq!(events.stats().rejected_foveated_events, 1);
    assert_eq!(events.latest_foveated_record(), Some(&record));
    assert_eq!(events.stats().rejected_wearable_samples, 0);
    assert!(events.is_user_calibration_needed().is_err());
    events.close();
    assert!(events.latest_foveated_record().is_none());
}

#[test]
fn rejects_wrong_or_nonfinite_arrival_limits_and_requires_clock_only_when_selected() {
    for seconds in [0., -1., f64::NAN, f64::INFINITY] {
        assert!(EyeEvents::with_arrival_limit(
            Association::LatestImage,
            true,
            Some(ArrivalLimit::LatestImage(seconds))
        )
        .is_err());
    }
    for mode in [
        Association::WearableOnly,
        Association::HtcBuffer,
        Association::MatchingFrameId,
    ] {
        assert!(
            EyeEvents::with_arrival_limit(mode, true, Some(ArrivalLimit::LatestImage(1.))).is_err()
        );
    }
    assert!(EyeEvents::with_arrival_limit(
        Association::LatestImage,
        true,
        Some(ArrivalLimit::MatchingFrameId(1.))
    )
    .is_err());
    let mut timed = EyeEvents::with_arrival_limit(
        Association::LatestImage,
        true,
        Some(ArrivalLimit::LatestImage(1.)),
    )
    .unwrap();
    assert!(timed.feed_message(&image(0, 2), 0).is_err());
    let mut untimed = EyeEvents::new(Association::HtcBuffer, true);
    assert!(untimed.feed_message(&wearable(2), 0).unwrap().is_some());
}

#[test]
fn latest_image_uses_both_half_arrivals_and_counts_partial_expiry_separately() {
    let mut events = EyeEvents::with_arrival_limit(
        Association::LatestImage,
        true,
        Some(ArrivalLimit::LatestImage(1.)),
    )
    .unwrap();
    let mut put = |msg: Message, t| events.feed_message_at(&msg, 0, Some(t)).unwrap().is_some();
    assert!(!put(image(1, 2), 10.));
    assert!(!put(image(0, 2), 10.5));
    assert!(put(wearable(3), 11.)); // Oldest half exactly at the limit.
    assert!(!put(wearable(4), 11.125)); // Youngest half is still in range.
    assert!(!put(wearable(5), 11.25)); // Cleared pair is not counted twice.
    assert!(!put(image(0, 4), 12.));
    assert!(!put(image(1, 4), 14.)); // Evict just the stale pending half.
    assert!(!put(wearable(5), 14.));
    assert!(!put(image(0, 4), 14.5));
    assert!(put(wearable(6), 14.75));
    assert!(!put(wearable(7), 14.25)); // Newest half is in the future.
    assert_eq!(events.stats().expired_partial_images, 1);
    assert_eq!(events.stats().expired_image_samples, 2);
    assert_eq!(events.stats().expired_match_samples, 0);
}

#[test]
fn matching_expires_pending_measurements_stereo_components_and_completed_ids() {
    let mut events = EyeEvents::with_arrival_limit(
        Association::MatchingFrameId,
        true,
        Some(ArrivalLimit::MatchingFrameId(1.)),
    )
    .unwrap();
    let mut put = |msg: Message, t| events.feed_message_at(&msg, 0, Some(t)).unwrap().is_some();
    assert!(!put(wearable(2), 1.));
    assert!(!put(image(0, 2), 2.));
    assert!(!put(image(1, 2), 2.25)); // The pending wearable aged out.
    assert!(put(wearable(2), 2.5));
    assert!(!put(wearable(2), 3.5)); // Completed ID still suppresses duplicates.
    assert!(!put(wearable(2), 3.625)); // Same ID can be reused after expiry.
    assert!(!put(image(0, 2), 3.625));
    assert!(put(image(1, 2), 3.625));
    assert!(!put(image(0, 4), 5.));
    assert!(!put(image(1, 4), 5.5));
    assert!(!put(wearable(4), 6.125)); // Resolved pair's older half aged out.
    assert!(!put(image(0, 4), 6.125));
    assert!(put(image(1, 4), 6.25));
    assert_eq!(events.stats().expired_match_samples, 2);
    assert_eq!(events.stats().expired_partial_images, 0);
    assert_eq!(events.stats().expired_image_samples, 0);
}

#[test]
fn image_arrival_and_completed_match_have_separate_clock_reads() {
    let mut events = EyeEvents::with_arrival_limit(
        Association::MatchingFrameId,
        true,
        Some(ArrivalLimit::MatchingFrameId(1.)),
    )
    .unwrap();
    events.feed_message_at(&image(0, 2), 0, Some(10.)).unwrap();
    events.feed_message_at(&wearable(2), 0, Some(10.5)).unwrap();
    // The second eye is timely when decoded. By the matching decision, the
    // first eye is too old, while the already-pending wearable remains valid.
    let mut times = [11., 11.125].into_iter();
    assert!(events
        .feed_message_with_clock(&image(1, 2), 0, || Ok(times.next().unwrap()))
        .unwrap()
        .is_none());
    assert!(times.next().is_none());
    assert_eq!(events.stats().expired_match_samples, 1);
    assert_eq!(events.stats().expired_partial_images, 0);
    events.feed_message_at(&image(0, 2), 0, Some(11.2)).unwrap();
    assert!(events
        .feed_message_at(&image(1, 2), 0, Some(11.25))
        .unwrap()
        .is_some());

    let mut latest = EyeEvents::with_arrival_limit(
        Association::LatestImage,
        true,
        Some(ArrivalLimit::LatestImage(1.)),
    )
    .unwrap();
    let mut never = || -> Result<f64> { panic!("no candidate needs age evaluation") };
    assert!(latest
        .feed_message_with_clock(&wearable(8), 0, &mut never)
        .unwrap()
        .is_none());
    assert!(latest
        .feed_message_with_clock(&event(0x50b, &[]), 0, never)
        .unwrap()
        .is_none());
}
