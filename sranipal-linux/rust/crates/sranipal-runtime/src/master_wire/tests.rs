use super::*;

#[test]
fn lifecycle_decodes_signed_handles_and_preserves_owner_and_sequence() {
    let mut packet = [
        0x10, 0x32, 0x54, 0xf6, 0xcd, 0xab, 0, 0, 0x00, 0x80, 0xff, 0x7f, 0xff, 0xff,
    ];
    for (code, command) in [
        (10, LifecycleCommand::Create),
        (11, LifecycleCommand::Initialize),
        (12, LifecycleCommand::Start),
        (13, LifecycleCommand::Stop),
        (14, LifecycleCommand::Release),
        (15, LifecycleCommand::Destroy),
        (16, LifecycleCommand::Link),
    ] {
        packet[6] = code;
        let req = LifecycleRequest::parse(&packet).unwrap();
        assert_eq!(req.command, command);
        assert_eq!(req.process_id, 0xf654_3210);
        assert_eq!(req.sequence, 0xabcd);
        assert_eq!(req.fields, [i16::MIN, i16::MAX, -1]);

        for status in [0_i32, -2, 1021, i32::MIN, i32::MAX] {
            let handle = -0x1234_5678_i32;
            let mut expected = vec![0xcd, 0xab];
            expected.extend(status.to_le_bytes());
            if code == 10 {
                expected.extend(handle.to_le_bytes());
            }
            assert_eq!(req.reply_len(), expected.len());
            let mut bytes = [0xa5; 12];
            let len = req.write_reply(status, handle, &mut bytes[1..]).unwrap();
            assert_eq!(&bytes[1..1 + len], expected);
            assert_eq!(bytes[0], 0xa5);
            assert!(bytes[1 + len..].iter().all(|&b| b == 0xa5));
            for available in 0..len {
                let mut short = vec![0xbc; available];
                assert_eq!(
                    req.write_reply(status, handle, &mut short),
                    Err(WireError::ShortOutput)
                );
                assert!(short.iter().all(|&b| b == 0xbc));
            }
        }
    }
}

#[test]
fn lifecycle_rejects_wrong_length_or_command_before_decoding_module_arguments() {
    for command in 10..=16 {
        let mut packet = [0u8; HEADER_BYTES + 1];
        packet[6] = command;
        for length in (0..HEADER_BYTES).chain([HEADER_BYTES + 1]) {
            assert_eq!(
                LifecycleRequest::parse(&packet[..length]),
                Err(WireError::InvalidRequest)
            );
        }
    }
    for command in [0_u16, 9, 17, 18, 0xff10, u16::MAX] {
        let mut packet = [0; HEADER_BYTES];
        packet[6..8].copy_from_slice(&command.to_le_bytes());
        assert_eq!(
            LifecycleRequest::parse(&packet),
            Err(WireError::InvalidRequest)
        );
    }
}

fn request_bytes(command: u16, ids: &[u16]) -> Vec<u8> {
    let mut packet = vec![0xa5; HEADER_BYTES + ids.len() * DESCRIPTOR_BYTES];
    packet[4..6].copy_from_slice(&0xfffe_u16.to_le_bytes());
    packet[6..8].copy_from_slice(&command.to_le_bytes());
    packet[8..10].copy_from_slice(&0xfedc_u16.to_le_bytes());
    packet[10..12].copy_from_slice(&(ids.len() as u16).to_le_bytes());
    for (entry, id) in packet[HEADER_BYTES..]
        .as_chunks_mut::<DESCRIPTOR_BYTES>()
        .0
        .iter_mut()
        .zip(ids)
    {
        entry[2..4].copy_from_slice(&id.to_le_bytes());
    }
    packet
}

fn encode(request: &MultiDataRequest, reply: &MultiDataReply<'_>) -> Vec<u8> {
    let required = request.reply_len(reply).unwrap();
    let mut buffer = vec![0xff; required + 2];
    assert_eq!(request.write_reply(reply, &mut buffer[1..]), Ok(required));
    assert_eq!(buffer[0], 0xff);
    assert_eq!(buffer[required + 1], 0xff);
    buffer[1..1 + required].to_vec()
}

#[test]
fn getter_round_trips_descriptor_order_and_duplicates_without_caller_addresses() {
    for command in [17, 18] {
        let packet = request_bytes(command, &[0xff00, 9, 0xff00]);
        let req = MultiDataRequest::parse(&packet).unwrap();
        assert_eq!((req.sequence, req.module_id), (0xfffe, 0xfedc));
        assert_eq!(req.sizes_only, command == 18);
        assert_eq!(req.fields, [0xff00, 9, 0xff00]);

        let sizes = [3, 0, 3];
        let bytes: &[&[u8]] = &[b"A\0B", b"", b"A\0B"];
        let reply = if command == 17 {
            MultiDataReply::Data(bytes)
        } else {
            MultiDataReply::Sizes(&sizes)
        };
        let encoded = encode(&req, &reply);
        let mut expected = vec![0; 6 + 24 * 3];
        expected[..2].copy_from_slice(&[0xfe, 0xff]);
        for index in 0..3 {
            let pos = 6 + index * 24;
            expected[pos + 2..pos + 4].copy_from_slice(&req.fields[index].to_le_bytes());
            expected[pos + 8..pos + 16].copy_from_slice(&sizes[index].to_le_bytes());
        }
        if command == 17 {
            expected.extend_from_slice(b"A\0BA\0B");
        }
        assert_eq!(encoded, expected);
    }
}

#[test]
fn original_forwarding_results_return_only_sequence_and_status_on_failure() {
    // Original API/runtime cases in evidence/runtime-output-lifecycle-conformance.json,
    // using one field with a declared size of 16 bytes.
    for command in [17, 18] {
        let req = MultiDataRequest::parse(&request_bytes(command, &[0])).unwrap();
        for status in [-1i32, 13, 1011] {
            let mut expected = vec![0xfe, 0xff];
            expected.extend(status.to_le_bytes());
            assert_eq!(encode(&req, &MultiDataReply::Status(status)), expected);
        }
        let reply = if command == 17 {
            MultiDataReply::Data(&[&[0u8; 16]])
        } else {
            MultiDataReply::Sizes(&[16])
        };
        assert_eq!(
            encode(&req, &reply).len(),
            if command == 17 { 46 } else { 30 }
        );
    }
}

#[test]
fn rejects_incomplete_excess_and_non_getter_requests() {
    let valid = request_bytes(17, &[7, 7]);
    for end in 0..valid.len() {
        assert_eq!(
            MultiDataRequest::parse(&valid[..end]),
            Err(WireError::InvalidRequest)
        );
    }
    let mut extra = valid;
    extra.push(0);
    for packet in [
        extra,
        request_bytes(17, &[]),
        request_bytes(18, &[0; 65]),
        request_bytes(19, &[0]),
    ] {
        assert_eq!(
            MultiDataRequest::parse(&packet),
            Err(WireError::InvalidRequest)
        );
    }
    let max = MultiDataRequest::parse(&request_bytes(18, &[65535; 64])).unwrap();
    assert_eq!(max.fields, [65535; 64]);
    let encoded = encode(&max, &MultiDataReply::Sizes(&[u64::MAX; 64]));
    assert_eq!(encoded.len(), 6 + 64 * 24);
    for descriptor in encoded[6..].as_chunks::<24>().0 {
        assert_eq!(&descriptor[8..16], &[255; 8]);
    }
}

#[test]
fn mismatched_result_shapes_and_short_buffers_preserve_the_destination() {
    let data = MultiDataRequest::parse(&request_bytes(17, &[0, 1])).unwrap();
    let sizes = MultiDataRequest::parse(&request_bytes(18, &[0, 1])).unwrap();
    let invalid = [
        (&data, MultiDataReply::Sizes(&[8, 9])),
        (&data, MultiDataReply::Data(&[b"one"])),
        (&data, MultiDataReply::Data(&[b"a", b"b", b"c"])),
        (&sizes, MultiDataReply::Data(&[b"a", b"b"])),
        (&sizes, MultiDataReply::Sizes(&[1])),
        (&sizes, MultiDataReply::Status(0)),
    ];
    let mut out = [0x7f; 256];
    for (req, reply) in invalid {
        assert_eq!(
            req.write_reply(&reply, &mut out),
            Err(WireError::InvalidReply)
        );
    }
    let reply = MultiDataReply::Data(&[b"a", b"b"]);
    for length in 0..data.reply_len(&reply).unwrap() {
        assert_eq!(
            data.write_reply(&reply, &mut out[..length]),
            Err(WireError::ShortOutput)
        );
    }
    assert_eq!(out, [0x7f; 256]);
}

#[test]
fn reserves_transport_identity_and_accepts_sixty_four_facial_images() {
    let req = MultiDataRequest::parse(&request_bytes(17, &[0; MAX_FIELDS])).unwrap();
    let available = MAX_REPLY_BYTES - (6 + MAX_FIELDS * 24);
    let chunk = available / MAX_FIELDS;
    let remainder = available % MAX_FIELDS;
    let backing = vec![0; chunk + remainder + 1];
    let mut fields = vec![&backing[..chunk]; MAX_FIELDS];
    fields[MAX_FIELDS - 1] = &backing[..chunk + remainder];
    assert_eq!(
        req.reply_len(&MultiDataReply::Data(&fields)),
        Ok(MAX_REPLY_BYTES)
    );
    fields[MAX_FIELDS - 1] = &backing[..chunk + remainder + 1];
    assert_eq!(
        req.reply_len(&MultiDataReply::Data(&fields)),
        Err(WireError::InvalidReply)
    );

    let large_image = &backing[..field_sizes(9).unwrap()[0]];
    assert_eq!(
        req.reply_len(&MultiDataReply::Data(&[large_image; 64])),
        Ok(6 + 64 * (24 + 320000))
    );
    assert!(field_sizes(13).is_none());
}
