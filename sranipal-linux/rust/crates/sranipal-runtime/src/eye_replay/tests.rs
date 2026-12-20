use super::*;
use sranipal_core::wire::wrap;

fn encoded() -> Vec<u8> {
    Message {
        words: [0x53, 0, 3, 0x505, 0],
        payload: vec![1; 9000],
    }
    .encode()
    .unwrap()
}

fn timed_header(magic: &[u8], mode_flags: &[u8]) -> Vec<u8> {
    [magic, mode_flags].concat()
}

fn record(bytes: &[u8], offset: i64) -> Vec<u8> {
    [
        &(bytes.len() as u32).to_le_bytes()[..],
        &offset.to_le_bytes(),
        bytes,
    ]
    .concat()
}

#[test]
fn captures_keep_mode_partial_policy_and_signed_offsets() {
    for (magic, options, selected, partial) in [
        (b"SREYET01", &[][..], Association::HtcBuffer, false),
        (b"SREYET02", &[2], Association::MatchingFrameId, false),
        (b"SREYET03", &[3, 0], Association::WearableOnly, false),
        (b"SREYET03", &[1, 1], Association::LatestImage, true),
    ] {
        let msg = encoded();
        let mut data = timed_header(magic, options);
        data.extend(record(&msg, i64::MIN));
        data.extend(record(&msg, i64::MAX));
        let mut replay = EyeReplay::new(&data[..], Format::Timed, None, false).unwrap();
        assert_eq!(replay.association, selected);
        assert_eq!(replay.allow_partial, partial);
        for offset in [i64::MIN, i64::MAX] {
            let event = replay.next_record().unwrap().unwrap();
            assert_eq!(event.offset_us, offset);
            assert_eq!(event.message.encode().unwrap(), msg);
        }
        assert!(replay.next_record().unwrap().is_none());
        let override_allowed = options.is_empty() || selected == Association::WearableOnly;
        assert_eq!(
            EyeReplay::new(
                &data[..],
                Format::Timed,
                Some(Association::WearableOnly),
                true
            )
            .is_ok(),
            override_allowed
        );
    }
}

#[test]
fn malformed_timed_header_record_prefix_and_opcode_fail_explicitly() {
    for src in [
        &b"SREYE"[..],
        b"SREYET04",
        b"SREYET02",
        b"SREYET02\x05",
        b"SREYET03\x00",
        b"SREYET03\x00\x02",
    ] {
        assert!(EyeReplay::new(src, Format::Timed, None, false).is_err());
    }
    let mut msg = encoded();
    msg[25] = 8;
    let mut invalid = vec![record(&msg, 42), vec![0; 1], vec![0; 12], vec![0xff; 12]];
    msg[25] = 0;
    for (index, value) in [(3, 0x52), (15, 0), (19, 12)] {
        let mut changed = msg.clone();
        changed[index] = value;
        invalid.push(record(&changed, 42));
    }
    let mut truncated = record(&msg, 0);
    truncated.pop();
    invalid.push(truncated);
    for body in invalid {
        let src = [&b"SREYET01"[..], &body].concat();
        assert!(EyeReplay::new(&src[..], Format::Timed, None, false)
            .unwrap()
            .next_record()
            .is_err());
    }
}

#[test]
fn all_raw_profiles_preserve_coalesced_events_across_buffer_boundaries() {
    let msg = encoded();
    let single = |mode| match mode {
        Mode::Service => msg.clone(),
        Mode::Total => wrap(&msg, 4, false).unwrap(),
        Mode::ExcludesPrefix => wrap(&msg, 4, true).unwrap(),
        Mode::Platform(_) => {
            let mut skipped = wrap(&msg, 2, false).unwrap();
            skipped.extend(wrap(&msg, 4, false).unwrap());
            skipped
        }
    };
    for mode in [
        Mode::Service,
        Mode::Total,
        Mode::ExcludesPrefix,
        Mode::Platform(2),
    ] {
        let data = single(mode).repeat(3);
        let prof = Format::Raw {
            mode,
            offset_us: -909,
        };
        let mut r = EyeReplay::new(&data[..], prof, None, false).unwrap();
        for _ in 0..3 {
            let rec = r.next_record().unwrap().unwrap();
            assert_eq!(rec.offset_us, -909);
            assert_eq!(rec.message.encode().unwrap(), msg);
        }
        assert!(r.next_record().unwrap().is_none());
        let mut truncated = EyeReplay::new(&data[..data.len() - 1], prof, None, false).unwrap();
        for _ in 0..2 {
            assert!(truncated.next_record().unwrap().is_some());
        }
        assert!(truncated.next_record().is_err());
    }
}
