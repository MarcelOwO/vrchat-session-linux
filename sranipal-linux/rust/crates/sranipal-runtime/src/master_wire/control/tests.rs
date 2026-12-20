use super::*;

fn packet(command: u16, parameter: i16, form: u16, body: &[u8]) -> Vec<u8> {
    let mut packet = vec![0xfe, 0xdc, 0xba, 0xf0, 0xef, 0xbe];
    packet.extend(command.to_le_bytes());
    packet.extend(i16::MIN.to_le_bytes());
    packet.extend(parameter.to_le_bytes());
    packet.extend(form.to_le_bytes());
    packet.extend(body);
    packet
}

#[test]
fn context_commands_accept_opaque_tails_and_module_info_ignores_its_twenty_reserved_bytes() {
    for (command, op) in [
        (1, ControlOperation::Register),
        (2, ControlOperation::Destroy),
    ] {
        for body in [&[][..], &[0xde, 0, 0xad], &[0xa5; 512]] {
            let req = ControlRequest::parse(&packet(command, -3, 0xffff, body)).unwrap();
            assert_eq!(req.operation, op);
            assert_eq!(req.process_id, 0xf0ba_dcfe);
            assert_eq!(req.sequence, 0xbeef);
            assert_eq!(req.module_id, i16::MIN);
            assert_eq!(req.parameter, -3);
        }
    }
    assert_eq!(
        ControlRequest::parse(&packet(21, -1, 0xffff, &[0xa7; 20]))
            .unwrap()
            .operation,
        ControlOperation::ModuleInfo
    );
}

#[test]
fn decodes_getters_and_preserves_setter_primitives() {
    use ControlOperation::*;
    for (form, param, size, op) in [
        (0, 3, 1, GetBool),
        (3, -5, 8, GetDouble),
        (4, 4, 8, GetCalibration),
        (4, i16::MIN, 8, GetClock),
    ] {
        let req = ControlRequest::parse(&packet(19, param, form, &vec![0xdb; size])).unwrap();
        assert_eq!(req.operation, op);
    }
    assert_eq!(
        ControlRequest::parse(&packet(20, -1, 0, &[255]))
            .unwrap()
            .operation,
        SetBool(255)
    );
    let nan = 0x7ff8_0000_0000_0001_u64;
    let SetDouble(n) = ControlRequest::parse(&packet(20, 1, 3, &nan.to_le_bytes()))
        .unwrap()
        .operation
    else {
        panic!("expected set double")
    };
    assert_eq!(n.to_bits(), nan);
    for param in [i16::MIN, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, i16::MAX] {
        let handle = -0x1234_5678_i32;
        let mut body = handle.to_le_bytes().to_vec();
        let point = matches!(param, 7 | 10).then_some([-0.0_f32, f32::INFINITY, -1234.5]);
        if let Some(coords) = point {
            body.extend(coords.into_iter().flat_map(f32::to_le_bytes));
        }
        let op = ControlRequest::parse(&packet(20, param, 4, &body))
            .unwrap()
            .operation;
        if (5..=12).contains(&param) {
            let SetCalibration {
                handle: actual,
                point: coords,
            } = op
            else {
                panic!("expected set calibration")
            };
            assert_eq!(actual, handle);
            assert_eq!(
                coords.map(|v| v.map(f32::to_bits)),
                point.map(|v| v.map(f32::to_bits))
            );
        } else {
            assert_eq!(op, UnsupportedCalibration);
        }
    }
}

#[test]
fn malformed_parameter_info_and_short_context_requests_are_rejected() {
    for (cmd, param, form, valid_size) in [
        (19, 7, 0, 1),
        (19, 4, 4, 8),
        (19, 5, 4, 8),
        (19, 7, 3, 8),
        (20, -1, 0, 1),
        (20, -1, 3, 8),
        (20, 7, 4, 16),
        (20, 10, 4, 16),
        (20, -1, 4, 4),
        (20, 8, 4, 4),
        (21, -1, 42, 20),
    ] {
        for n in 0..=22 {
            let got = ControlRequest::parse(&packet(cmd, param, form, &vec![0; n]));
            assert_eq!(
                got.is_ok(),
                n == valid_size,
                "cmd {cmd} parameter {param} form {form}, bytes {n}"
            );
        }
    }
    for cmd in [1, 2, 19, 20, 21] {
        for cut in 0..HEADER_BYTES {
            assert_eq!(
                ControlRequest::parse(&packet(cmd, 0, 0, &[])[..cut]),
                Err(WireError::InvalidRequest)
            );
        }
    }
    for (cmd, form) in [
        (0, 0),
        (10, 0),
        (17, 0),
        (22, 0),
        (19, 1),
        (19, 2),
        (20, 1),
        (20, 0xffff),
    ] {
        assert_eq!(
            ControlRequest::parse(&packet(cmd, 0, form, &[0; 8])),
            Err(WireError::InvalidRequest)
        );
    }
}

#[test]
fn all_reply_layouts_keep_sequence_status_and_only_requested_output_bytes() {
    let record = std::array::from_fn(|i| (i * 13) as u8);
    let nan = 0x7ff8_0000_0000_0001_u64;
    for (cmd, param, form, body_len, value, payload) in [
        (1, 0, 0, 0, ControlReply::Empty, vec![]),
        (2, 0, 0, 0, ControlReply::Empty, vec![]),
        (19, 1, 0, 1, ControlReply::Bool(true), vec![1]),
        (19, 1, 0, 1, ControlReply::Bool(false), vec![0]),
        (
            19,
            2,
            3,
            8,
            ControlReply::Double(f64::from_bits(nan)),
            nan.to_le_bytes().to_vec(),
        ),
        (
            19,
            4,
            4,
            8,
            ControlReply::Handle(-0x1234567),
            vec![0x99, 0xba, 0xdc, 0xfe, 0, 0, 0, 0],
        ),
        (
            19,
            1,
            4,
            8,
            ControlReply::Clock([0x76543210, 0xfedcba98]),
            vec![0x10, 0x32, 0x54, 0x76, 0x98, 0xba, 0xdc, 0xfe],
        ),
        (20, 1, 0, 1, ControlReply::Empty, vec![]),
        (20, 1, 3, 8, ControlReply::Empty, vec![]),
        (20, 9, 4, 4, ControlReply::Empty, vec![]),
        (20, 7, 4, 16, ControlReply::Empty, vec![]),
        (
            21,
            0,
            0,
            20,
            ControlReply::ModuleInfo(record),
            record.to_vec(),
        ),
    ] {
        let req = ControlRequest::parse(&packet(cmd, param, form, &vec![0xa5; body_len])).unwrap();
        for status in [i32::MIN, -2_i32, 0, 1021, i32::MAX] {
            let mut expected = vec![0xef, 0xbe];
            expected.extend(status.to_le_bytes());
            expected.extend(&payload);
            let mut out = [0x9f; 27];
            assert_eq!(req.reply_len(), expected.len());
            assert_eq!(req.write_reply(status, value, &mut out), Ok(expected.len()));
            assert_eq!(&out[..expected.len()], expected);
            assert!(out[expected.len()..].iter().all(|&v| v == 0x9f));
        }
        let mut short = vec![0x9f; req.reply_len() - 1];
        assert_eq!(
            req.write_reply(0, value, &mut short),
            Err(WireError::ShortOutput)
        );
        assert!(short.iter().all(|&v| v == 0x9f));
        let wrong = if body_len == 1 && cmd == 19 {
            ControlReply::Empty
        } else {
            ControlReply::Bool(false)
        };
        let mut out = [0xa7; 26];
        assert_eq!(
            req.write_reply(1, wrong, &mut out),
            Err(WireError::InvalidReply)
        );
        assert_eq!(out, [0xa7; 26]);
    }
    let req = ControlRequest::parse(&packet(20, 4, 4, &[0; 4])).unwrap();
    let mut out = [0x9f; 6];
    assert_eq!(
        req.write_reply(0, ControlReply::Empty, &mut out),
        Err(WireError::InvalidReply)
    );
    assert_eq!(out, [0x9f; 6]);
    assert_eq!(req.write_reply(1, ControlReply::Empty, &mut out), Ok(6));
    assert_eq!(out, [0xef, 0xbe, 1, 0, 0, 0]);
}
