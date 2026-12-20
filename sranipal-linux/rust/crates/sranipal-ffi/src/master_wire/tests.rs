use super::*;
use std::{mem::MaybeUninit, ptr};

fn request(command: u16, fields: &[u16]) -> Vec<u8> {
    let mut packet = vec![0xd3; 14 + 24 * fields.len()];
    for (index, value) in [
        (4, 0x5678u16),
        (6, command),
        (8, 0),
        (10, fields.len() as u16),
    ] {
        packet[index..index + 2].copy_from_slice(&value.to_le_bytes());
    }
    for (desc, id) in packet[14..].chunks_mut(24).zip(fields) {
        desc[2..4].copy_from_slice(&id.to_le_bytes());
    }
    packet
}

#[test]
fn decodes_unsigned_ids_zero_handle_and_clears_unused_output() {
    let mut p = request(17, &[0xffff, 5, 5]);
    let mut result = MaybeUninit::<SrlSdkOutputRequest>::uninit();
    assert_eq!(srl_sdk_output_abi_version(), 1);
    assert_eq!(size_of::<SrlSdkOutputRequest>(), 136);
    unsafe {
        assert_eq!(
            srl_sdk_output_parse(p.as_ptr(), p.len(), result.as_mut_ptr()),
            0
        );
        let mut result = result.assume_init();
        assert_eq!(
            (
                result.sequence,
                result.module_id,
                result.command,
                result.count
            ),
            (0x5678, 0, 17, 3)
        );
        assert_eq!(result.fields[..3], [0xffff, 5, 5]);
        assert!(result.fields[3..].iter().all(|&f| f == 0));
        p[6] = 19;
        assert_eq!(srl_sdk_output_parse(p.as_ptr(), p.len(), &mut result), 1);
        assert_eq!(result.command, 17);
        assert_eq!(srl_sdk_output_parse(ptr::null(), 0, &mut result), 1);
        assert_eq!(srl_sdk_output_parse(p.as_ptr(), usize::MAX, &mut result), 1);
    }
}

#[test]
fn copies_complete_binary_fields_with_short_buffer_transactionality() {
    let p = request(17, &[9, 0]);
    let value = [0x42u8, 0, 0xee];
    let fields = [
        SrlSdkOutputField {
            data: value.as_ptr(),
            length: value.len() as u64,
        },
        SrlSdkOutputField {
            data: ptr::null(),
            length: 0,
        },
    ];
    let mut needed = 999;
    let wire_len = 6 + 2 * 24 + 3;
    let mut bytes = vec![0xa5; wire_len + 7];
    unsafe {
        let reply = |out, cap, n| {
            srl_sdk_output_reply(
                p.as_ptr(),
                p.len(),
                0,
                fields.as_ptr(),
                fields.len(),
                out,
                cap,
                n,
            )
        };
        assert_eq!(reply(ptr::null_mut(), 0, &mut needed), 0);
        assert_eq!(needed, wire_len);
        needed = 0;
        assert_eq!(reply(bytes.as_mut_ptr(), wire_len - 1, &mut needed), 2);
        assert_eq!(needed, wire_len);
        assert!(bytes.iter().all(|&b| b == 0xa5));
        assert_eq!(reply(bytes.as_mut_ptr(), bytes.len(), &mut needed), 0);
    }
    let mut expected = vec![0; wire_len];
    expected[..2].copy_from_slice(&0x5678u16.to_le_bytes());
    expected[8] = 9;
    expected[14] = 3;
    expected[54..].copy_from_slice(&value);
    assert_eq!(bytes[..wire_len], expected);
    assert!(bytes[wire_len..].iter().all(|&b| b == 0xa5));
}

#[test]
fn size_only_supports_full_u64_and_failure_only_returns_sdk_status() {
    let p = request(18, &[77]);
    let mut needed = 0;
    let mut output = [0x6c; 32];
    let field = SrlSdkOutputField {
        data: ptr::null(),
        length: u64::MAX,
    };
    unsafe {
        assert_eq!(
            srl_sdk_output_reply(
                p.as_ptr(),
                p.len(),
                0,
                &field,
                1,
                output.as_mut_ptr(),
                output.len(),
                &mut needed
            ),
            0
        );
        assert_eq!(needed, 30);
        assert_eq!(&output[14..22], &u64::MAX.to_le_bytes());
        output.fill(0x6c);
        assert_eq!(
            srl_sdk_output_reply(
                p.as_ptr(),
                p.len(),
                -42,
                ptr::null(),
                0,
                output.as_mut_ptr(),
                output.len(),
                &mut needed
            ),
            0
        );
        assert_eq!(needed, 6);
        assert_eq!(output[2..6], (-42i32).to_le_bytes());
        assert!(output[6..].iter().all(|&b| b == 0x6c));
    }
}

#[test]
fn invalid_spans_counts_and_overlaps_preserve_outputs() {
    let p = request(17, &[3]);
    let mut out = [0xaau8; 128];
    let mut needed = 55usize;
    let mut field = SrlSdkOutputField {
        data: ptr::null(),
        length: 1,
    };
    let normal_out = out.as_mut_ptr();
    unsafe {
        let check = |field, count, out_ptr, size_ptr| {
            assert_eq!(
                srl_sdk_output_reply(
                    p.as_ptr(),
                    p.len(),
                    0,
                    field,
                    count,
                    out_ptr,
                    out.len(),
                    size_ptr
                ),
                1
            );
        };
        check(&field, 1, normal_out, &mut needed); // NULL with nonzero length
        field.data = p.as_ptr();
        field.length = u64::MAX;
        check(&field, 1, normal_out, &mut needed); // reject before dereferencing
        field.data = normal_out;
        field.length = 1;
        check(&field, 1, normal_out, &mut needed); // output overlaps field value
        field.data = (&needed as *const usize).cast();
        check(&field, 1, normal_out, &mut needed);
        field.data = p.as_ptr();
        check(&field, 2, normal_out, &mut needed); // mismatched field count
        check(&field, 65, normal_out, &mut needed); // array overflow
        check(&field, 1, normal_out, ptr::null_mut()); // missing needed
        check(&field, 1, ptr::null_mut(), &mut needed); // NULL with capacity
        check(&field, 1, (&mut needed as *mut usize).cast(), &mut needed);
        assert_eq!(
            srl_sdk_output_reply(
                p.as_ptr(),
                p.len(),
                -1,
                &field,
                0,
                normal_out,
                out.len(),
                &mut needed
            ),
            1
        );
    }
    assert_eq!(needed, 55);
    assert_eq!(out, [0xaa; 128]);
}
