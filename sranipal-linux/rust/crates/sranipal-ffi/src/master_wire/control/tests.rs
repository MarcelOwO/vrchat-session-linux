use super::*;
use std::{
    mem::{offset_of, size_of, MaybeUninit},
    ptr,
};

fn packet(command: u16, parameter: i16, format: u16, payload: &[u8]) -> Vec<u8> {
    let mut p = 0xff338822u32.to_le_bytes().to_vec();
    p.extend_from_slice(&0xfeedu16.to_le_bytes());
    p.extend_from_slice(&command.to_le_bytes());
    p.extend_from_slice(&(-43i16).to_le_bytes());
    p.extend_from_slice(&parameter.to_le_bytes());
    p.extend_from_slice(&format.to_le_bytes());
    p.extend_from_slice(payload);
    p
}

fn decoded(p: &[u8]) -> SrlSdkControlRequest {
    let mut out = MaybeUninit::uninit();
    unsafe {
        assert_eq!(
            srl_sdk_control_parse(p.as_ptr(), p.len(), out.as_mut_ptr()),
            0
        );
        out.assume_init()
    }
}

#[test]
fn control_abi_preserves_headers_and_operation_specific_inputs() {
    assert_eq!(srl_sdk_control_abi_version(), 1);
    assert_eq!(size_of::<SrlSdkControlRequest>(), 40);
    assert_eq!(offset_of!(SrlSdkControlRequest, sequence), 28);
    assert_eq!(size_of::<SrlSdkControlValue>(), 48);
    assert_eq!(offset_of!(SrlSdkControlValue, module_info), 21);
    for (p, op) in [
        (packet(1, -12, 9, &[0xff; 35]), 1),
        (packet(2, -12, 1, &[0xfe]), 2),
        (packet(19, -12, 0, &[0xcc]), 3),
        (packet(19, -12, 3, &[0xab; 8]), 5),
        (packet(19, 4, 4, &[0xaf; 8]), 7),
        (packet(20, -12, 4, &[0; 4]), 9),
        (packet(19, -12, 4, &[0; 8]), 10),
        (packet(21, -12, 88, &[0x55; 20]), 11),
    ] {
        let req = decoded(&p);
        assert_eq!((req.sequence, req.operation), (0xfeed, op));
        assert_eq!(req.process_id, 0xff338822);
        assert_eq!(req.module_id, -43);
        assert_eq!(req.parameter, i16::from_le_bytes([p[10], p[11]]));
        assert_eq!((req.bool_value, req.point_count, req.reserved), (0, 0, 0));
    }
    let req = decoded(&packet(20, 12, 0, &[200]));
    assert_eq!((req.operation, req.bool_value), (4, 200));
    let bits = 0x7ff8_0000_aabb_ccddu64;
    let req = decoded(&packet(20, -1, 3, &bits.to_le_bytes()));
    assert_eq!((req.operation, req.double_value.to_bits()), (6, bits));

    let mut payload = (-900i32).to_le_bytes().to_vec();
    let without_point = decoded(&packet(20, 5, 4, &payload));
    assert_eq!(
        (
            without_point.operation,
            without_point.handle,
            without_point.point_count
        ),
        (8, -900, 0)
    );
    let xyz = [-0.0f32, -1.25, f32::INFINITY];
    for component in xyz {
        payload.extend_from_slice(&component.to_le_bytes());
    }
    for parameter in [7, 10] {
        let req = decoded(&packet(20, parameter, 4, &payload));
        assert_eq!((req.operation, req.handle, req.point_count), (8, -900, 3));
        assert_eq!(req.point.map(f32::to_bits), xyz.map(f32::to_bits));
    }
}

#[test]
fn replies_include_typed_sdk_error_payloads_and_never_truncate() {
    let value = SrlSdkControlValue {
        double_value: -13.5,
        low: u32::MAX,
        high: 0xab12cd34,
        handle: -45,
        bool_value: 0x80,
        module_info: std::array::from_fn(|i| (i * 7) as u8),
        reserved: [0; 7],
    };
    for (p, data) in [
        (packet(1, 0, 0, &[]), vec![]),
        (packet(2, 0, 0, &[]), vec![]),
        (packet(20, 0, 0, &[2]), vec![]),
        (packet(20, 8, 4, &[0; 4]), vec![]),
        (packet(20, 12, 3, &[0; 8]), vec![]),
        (packet(19, 0, 0, &[0xff]), vec![1]),
        (
            packet(19, 0, 3, &[0; 8]),
            value.double_value.to_le_bytes().to_vec(),
        ),
        (
            packet(19, 4, 4, &[0; 8]),
            [value.handle.to_le_bytes(), [0; 4]].concat(),
        ),
        (
            packet(19, 2, 4, &[0; 8]),
            [value.low.to_le_bytes(), value.high.to_le_bytes()].concat(),
        ),
        (packet(21, 0, 0, &[0; 20]), value.module_info.to_vec()),
    ] {
        let payload: *const _ = if data.is_empty() { ptr::null() } else { &value };
        let status = -23i32;
        let reply = |out, cap, needed| unsafe {
            srl_sdk_control_reply(p.as_ptr(), p.len(), status, payload, out, cap, needed)
        };
        let mut needed = 0;
        let length = 6 + data.len();
        assert_eq!(reply(ptr::null_mut(), 0, &mut needed), 0);
        assert_eq!(needed, length);
        let mut out = [0x77; 28];
        needed = 0;
        assert_eq!(reply(out.as_mut_ptr(), length - 1, &mut needed), 2);
        assert_eq!(needed, length);
        assert_eq!(out, [0x77; 28]);
        assert_eq!(reply(out.as_mut_ptr(), out.len(), &mut needed), 0);
        assert_eq!(&out[..2], &0xfeedu16.to_le_bytes());
        assert_eq!(&out[2..6], &status.to_le_bytes());
        assert_eq!(&out[6..length], data);
        assert!(out[length..].iter().all(|&b| b == 0x77));
    }
}

#[test]
fn invalid_requests_missing_values_and_overlap_leave_outputs_intact() {
    #[repr(align(16))]
    struct Aligned([u8; 64]);
    let p = packet(19, -3, 3, &[0x19; 8]);
    let mut out = Aligned([0xd5; 64]);
    let mut src = Aligned([0; 64]);
    src.0[..p.len()].copy_from_slice(&p);
    let dst = out.0.as_mut_ptr();
    let input = src.0.as_mut_ptr();
    let mut values = Aligned([0; 64]);
    let reply_value = values.0.as_mut_ptr();
    let mut needed = 983usize;
    unsafe {
        assert_eq!(srl_sdk_control_parse(input, p.len() - 1, dst.cast()), 1);
        assert_eq!(srl_sdk_control_parse(input, p.len(), input.cast()), 1);
        assert_eq!(srl_sdk_control_parse(input, p.len(), dst.add(1).cast()), 1);
        let reply = |v, ptr, cap, n| srl_sdk_control_reply(input, p.len(), 1, v, ptr, cap, n);
        assert_eq!(reply(ptr::null(), dst, 26, &mut needed), 1);
        assert_eq!(reply(reply_value.add(1).cast(), dst, 26, &mut needed), 1);
        assert_eq!(reply(reply_value.cast(), reply_value, 26, &mut needed), 1);
        assert_eq!(reply(reply_value.cast(), dst, 26, reply_value.cast()), 1);
        assert_eq!(reply(reply_value.cast(), dst, 26, dst.cast()), 1);
        assert_eq!(reply(reply_value.cast(), input, 26, &mut needed), 1);
        assert_eq!(
            reply(reply_value.cast(), ptr::null_mut(), 26, &mut needed),
            1
        );
    }
    assert_eq!(out.0, [0xd5; 64]);
    assert_eq!(needed, 983);
    assert_eq!(src.0[..p.len()], p);
}

#[test]
fn unsupported_calibration_returns_the_sdk_status_without_typed_payload() {
    let p = packet(20, 13, 4, &[0xee; 4]);
    let mut output = [0x3c; 8];
    let mut needed = 321;
    for (status, expected) in [(0, 1), (1, 0)] {
        let result = unsafe {
            srl_sdk_control_reply(
                p.as_ptr(),
                p.len(),
                status,
                ptr::null(),
                output.as_mut_ptr(),
                output.len(),
                &mut needed,
            )
        };
        assert_eq!(result, expected);
        if status == 0 {
            assert_eq!((needed, output), (321, [0x3c; 8]));
        }
    }
    assert_eq!(needed, 6);
    assert_eq!(output, [0xed, 0xfe, 1, 0, 0, 0, 0x3c, 0x3c]);
}
