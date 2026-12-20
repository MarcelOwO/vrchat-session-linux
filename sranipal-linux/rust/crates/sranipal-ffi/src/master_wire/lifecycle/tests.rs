use super::*;
use std::{
    mem::{align_of, size_of, MaybeUninit},
    ptr,
};

fn packet(command: u16) -> [u8; 14] {
    let mut p = [
        0xdc, 0xfe, 0x98, 0xba, 0x67, 0x85, 0, 0, 0, 0x80, 0xff, 0x7f, 0xff, 0xff,
    ];
    p[6..8].copy_from_slice(&command.to_le_bytes());
    p
}

#[test]
fn decodes_full_pid_sequence_and_signed_words_for_each_command() {
    assert_eq!(srl_sdk_lifecycle_abi_version(), 1);
    assert_eq!(size_of::<SrlSdkLifecycleRequest>(), 16);
    assert_eq!(align_of::<SrlSdkLifecycleRequest>(), 4);
    for command in 10..=16 {
        let p = packet(command);
        let mut out = MaybeUninit::uninit();
        let req = unsafe {
            assert_eq!(
                srl_sdk_lifecycle_parse(p.as_ptr(), p.len(), out.as_mut_ptr()),
                0
            );
            out.assume_init()
        };
        assert_eq!(req.process_id, 0xba98_fedc);
        assert_eq!(req.sequence, 0x8567);
        assert_eq!(req.command, command);
        assert_eq!(
            [req.module, req.destination, req.mode],
            [i16::MIN, i16::MAX, -1]
        );
        assert_eq!(req.reserved, 0);
    }
}

#[test]
fn size_queries_short_buffers_and_complete_replies_include_signed_create_result() {
    for command in 10..=16 {
        let p = packet(command);
        let length = if command == 10 { 10 } else { 6 };
        for status in [0, i32::MIN] {
            let reply = |out, cap, needed| unsafe {
                srl_sdk_lifecycle_reply(p.as_ptr(), p.len(), status, -12345, out, cap, needed)
            };
            let mut needed = 99;
            assert_eq!(reply(ptr::null_mut(), 0, &mut needed), 0);
            assert_eq!(needed, length);
            let mut out = [0xcd; 12];
            needed = 99;
            assert_eq!(reply(out.as_mut_ptr(), length - 1, &mut needed), 2);
            assert_eq!(needed, length);
            assert_eq!(out, [0xcd; 12]);
            assert_eq!(reply(out.as_mut_ptr(), out.len(), &mut needed), 0);
            assert_eq!(needed, length);
            let mut expected = [0xcd; 12];
            expected[..2].copy_from_slice(&0x8567u16.to_le_bytes());
            expected[2..6].copy_from_slice(&status.to_le_bytes());
            if command == 10 {
                expected[6..10].copy_from_slice(&(-12345i32).to_le_bytes());
            }
            assert_eq!(out, expected);
        }
    }
}

#[test]
fn malformed_packets_and_conflicting_ranges_leave_caller_storage_intact() {
    #[repr(align(16))]
    struct Aligned([u8; 32]);
    let mut input = Aligned([0; 32]);
    input.0[..14].copy_from_slice(&packet(16));
    let mut output = Aligned([0xee; 32]);
    let out = output.0.as_mut_ptr();
    let p = input.0.as_mut_ptr();
    let mut needed = 78usize;
    unsafe {
        for (buf, len) in [
            (p.cast_const(), 13),
            (p.cast_const(), 15),
            (ptr::null(), 14),
        ] {
            assert_eq!(srl_sdk_lifecycle_parse(buf, len, out.cast()), 1);
            assert_eq!(
                srl_sdk_lifecycle_reply(buf, len, -1, 0, out, 12, &mut needed),
                1
            );
        }
        assert_eq!(srl_sdk_lifecycle_parse(p, 14, ptr::null_mut()), 1);
        assert_eq!(srl_sdk_lifecycle_parse(p, 14, out.add(1).cast()), 1);
        assert_eq!(srl_sdk_lifecycle_parse(p, 14, p.add(4).cast()), 1);
        let reply = |dst, cap, n| srl_sdk_lifecycle_reply(p, 14, -1, 0, dst, cap, n);
        assert_eq!(reply(ptr::null_mut(), 1, &mut needed), 1);
        assert_eq!(reply(out, usize::MAX, &mut needed), 1);
        assert_eq!(reply(out, 12, ptr::null_mut()), 1);
        assert_eq!(reply(out, 12, out.cast()), 1);
        assert_eq!(reply(out, 12, p.cast()), 1);
        assert_eq!(reply(out, 12, out.add(17).cast()), 1);
        assert_eq!(reply(p.add(10), 12, &mut needed), 1);
        assert_eq!(input.0[..14], packet(16));
        input.0[..14].copy_from_slice(&packet(17));
        assert_eq!(srl_sdk_lifecycle_parse(p, 14, out.cast()), 1);
        assert_eq!(reply(out, 12, &mut needed), 1);
    }
    assert_eq!(output.0, [0xee; 32]);
    assert_eq!(needed, 78);
}
