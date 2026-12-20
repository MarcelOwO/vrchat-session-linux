use super::*;

#[test]
fn calibration_q42_limits_and_exact_source_bytes() {
    let mut args = (-2097152.0f32).to_le_bytes().to_vec();
    args.extend(0f32.to_le_bytes());
    args.extend(3u32.to_le_bytes());
    let out = command_payload(1030, &args).unwrap();
    assert_eq!(&out[..5], &[4, 0, 0, 0, 8]);
    assert_eq!(&out[5..13], &i64::MIN.to_be_bytes());
    args[..4].copy_from_slice(&2097152f32.to_le_bytes());
    assert_eq!(command_payload(1030, &args), Err(Error::Coordinate));
    args[..4].copy_from_slice(&f32::NAN.to_le_bytes());
    assert_eq!(command_payload(1030, &args), Err(Error::Coordinate));
}
#[test]
fn command_shape_and_repeated_fields_reject_before_publication() {
    assert_eq!(command_payload(1010, &[0]), Err(Error::Trailing));
    assert_eq!(command_payload(999, &[]), Err(Error::Unsupported));
    let args = [0x505u32, 2, 7, 7]
        .iter()
        .flat_map(|v| v.to_le_bytes())
        .collect::<Vec<_>>();
    assert_eq!(command_payload(1220, &args), Err(Error::Selection));
    assert_eq!(
        command_payload(1620, &0f32.to_le_bytes()),
        Err(Error::Frequency)
    );
    assert_eq!(
        command_payload(1620, &32768f32.to_le_bytes()),
        Err(Error::Frequency)
    );
}
#[test]
fn empty_challenge_profile_policy_and_known_ppu_digest() {
    let mut body = Vec::new();
    uint(&mut body, 17);
    uint(&mut body, 31);
    blob(&mut body, b"");
    let ppu = authorize(1, &body).unwrap();
    assert_eq!(ppu.len(), 43);
    assert_eq!(
        &ppu[27..43],
        &[
            0xbd, 0x9b, 0x64, 0xfb, 0x08, 0x96, 0x36, 0x31, 0x14, 0x98, 0xfc, 0x19, 0xfb, 0x68,
            0xf1, 0xd1
        ]
    );
    assert_eq!(&ppu[..18], &body[..18]);
    assert_eq!(authorize(3, &body), Err(Error::Challenge));
    assert_eq!(authorize(2, &body).unwrap().len(), 68);
    body.push(0);
    assert_eq!(authorize(1, &body), Err(Error::Trailing));
}
#[test]
fn unit_information_trims_only_platform_c_strings() {
    let mut body = Vec::new();
    for value in [b"a\0z".as_slice(), b"model", b"line", b"firmware"] {
        body.push(20);
        body.extend((value.len() as u32 + 4).to_be_bytes());
        body.extend((value.len() as u32).to_be_bytes());
        body.extend(value);
    }
    let platform = decode_reply(1420, 2, &body).unwrap();
    let revision = decode_reply(1420, 1, &body).unwrap();
    assert_eq!(&platform[..5], &[1, 0, 0, 0, b'a']);
    assert_eq!(&revision[..7], &[3, 0, 0, 0, b'a', 0, b'z']);
    for n in 0..body.len() {
        assert!(decode_reply(1420, 2, &body[..n]).is_err());
    }
}
#[test]
fn tracker_numeric_source_rules_and_presence_slots() {
    for (text, value) in [
        (b"-1".as_slice(), u32::MAX),
        (b"078", 7),
        (b"-0xffffffff", 1),
        (b"0X10end", 270),
        (b"99999999999999999999", u32::MAX),
    ] {
        assert_eq!(parse_tracker_uint32(text).unwrap(), value);
    }
    let mut fields = 1u32.to_le_bytes().to_vec();
    fields.extend(7u32.to_le_bytes());
    text(&mut fields, b"-1");
    let out = tracker_record(&fields, &[0x5a; 48]).unwrap();
    assert_eq!(&out[..40], &[0x5a; 40]);
    assert_eq!(&out[40..44], &u32::MAX.to_le_bytes());
    assert_eq!(&out[44..48], &1u32.to_le_bytes());
}
#[test]
fn frequency_lists_consume_all_input_but_retain_ten_values() {
    let mut body = vec![0x18];
    body.extend(52u32.to_be_bytes());
    body.extend(12u32.to_be_bytes());
    for n in 0..12 {
        body.extend((n * 65536i32).to_be_bytes());
    }
    let out = decode_reply(1630, 0, &body).unwrap();
    assert_eq!(out.len(), 44);
    assert_eq!(&out[..4], &10u32.to_le_bytes());
    body.pop();
    assert!(decode_reply(1630, 0, &body).is_err());
}

#[test]
fn advanced_rate_parser_and_canonical_codec_consume_identical_ordered_pairs() {
    for count in [0, 3, 4094] {
        let mut body = Vec::new();
        descriptor(&mut body, ((count + 1) << 16) | 0x100);
        uint(&mut body, 85);
        let expected: Vec<_> = (0..count).map(|mode| (mode, 60 + mode % 2)).collect();
        let mut canonical = count.to_le_bytes().to_vec();
        for &(mode, hz) in &expected {
            descriptor(&mut body, 0x22af8);
            uint(&mut body, mode);
            uint(&mut body, hz);
            canonical.extend(mode.to_le_bytes());
            canonical.extend(hz.to_le_bytes());
        }
        assert_eq!(advanced_frequency_pairs(&body).unwrap(), expected);
        assert_eq!(decode_reply(1670, 0, &body).unwrap(), canonical);
        if count != 0 {
            let last_tag = body.len() - 9;
            body[last_tag] = 0;
            assert_eq!(advanced_frequency_pairs(&body), Err(Error::Type));
            assert_eq!(decode_reply(1670, 0, &body), Err(Error::Type));
        }
        body.push(0);
        assert_eq!(advanced_frequency_pairs(&body), Err(Error::Descriptor));
    }
}
