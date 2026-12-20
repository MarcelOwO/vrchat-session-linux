//! Calibration result codes for received device replies. Wire, parser,
//! platform transaction, Stream Engine and HTC SDK status are separate
//! domains. The recovered handlers and their coverage are recorded in
//! evidence/calibration-{response-status,restore-status,status-mapping}.json.
use std::fmt;

#[derive(Debug, PartialEq, Eq)]
pub struct UnsupportedOpcode;

impl fmt::Display for UnsupportedOpcode {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("Calibration response opcode is not source checked")
    }
}

impl std::error::Error for UnsupportedOpcode {}

// EyeCameraDevice.dll, 0x180002120. The input switch uses unsigned indexing
// even when the Stream Engine supplies a signed result.
const STREAM_TO_HTC: [i32; 18] = [
    0, 1027, 1025, 1018, 1031, 1028, 1022, 1029, 1, 1026, -2, 1026, 13, 1030, 1021, 1017, 1032,
    1005,
];

pub fn htc_error_from_stream_engine(error: u32) -> i32 {
    STREAM_TO_HTC.get(error as usize).copied().unwrap_or(319)
}

pub const PROTOCOL_STATE_ERROR: u32 = 0x20000508;

// platform_runtime_VR4U2P2_service.exe, 0x414fa0. The two ranges
// 0x2000050A..0x2000050F and 0x20000510..0x20000516 are distinct.
fn parser_error(status: u32) -> usize {
    match status {
        0 => 0,
        0x20000402 => 7,
        0x20000407 | 0x20000502 | 0x20000511..=0x20000514 => 11,
        0x2000040a => 8,
        0x20000500 => 9,
        0x20000501 => 10,
        0x20000503 => 12,
        0x20000504 => 13,
        0x20000505 => 14,
        0x20000506 => 15,
        0x20000507 => 16,
        PROTOCOL_STATE_ERROR => 17,
        0x20000509 => 18,
        0x20000510 => 19,
        0x20000515 => 20,
        0x20000516 => 21,
        _ => 2,
    }
}

// Original service, 0x641520 and 0x6315d0.
const PARSER_TO_PLATFORM: [usize; 22] = [
    0, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 7, 1, 2, 11, 2, 1, 9, 3, 1, 1, 10,
];
const PLATFORM_TO_STREAM: [u32; 12] = [0, 1, 3, 2, 7, 1, 1, 10, 7, 4, 1, 11];

fn stream_error(status: u32, state_error: u32) -> u32 {
    let platform = PARSER_TO_PLATFORM[parser_error(status)];
    if platform == 9 {
        state_error
    } else {
        PLATFORM_TO_STREAM[platform]
    }
}

/// A successful stop acknowledgement has a subsequent restore decision. Its
/// final SDK result cannot be obtained from this reply alone.
pub fn stream_error_from_calibration_response(
    opcode: u32,
    status: u32,
) -> Result<Option<u32>, UnsupportedOpcode> {
    let state_error = match opcode {
        1010 | 1470 => 8,
        1020 if status == 0 => return Ok(None),
        1020 | 1030 | 1031 | 1060 | 1070 | 1080 | 1081 => 9,
        _ => return Err(UnsupportedOpcode),
    };
    Ok(Some(stream_error(status, state_error)))
}

pub fn htc_error_from_calibration_response(
    opcode: u32,
    status: u32,
) -> Result<Option<i32>, UnsupportedOpcode> {
    Ok(stream_error_from_calibration_response(opcode, status)?.map(htc_error_from_stream_engine))
}

/// The stop handler received the response to its follow-up apply (1110).
pub fn htc_error_from_stop_restore_response(status: u32) -> i32 {
    htc_error_from_stream_engine(stream_error(status, 9))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sdk_switch_preserves_negative_output_and_defaults_on_unsigned_input() {
        let expected = [
            0, 1027, 1025, 1018, 1031, 1028, 1022, 1029, 1, 1026, -2, 1026, 13, 1030, 1021, 1017,
            1032, 1005,
        ];
        for (input, result) in expected.into_iter().enumerate() {
            assert_eq!(htc_error_from_stream_engine(input as u32), result);
        }
        for value in [18, 319, 0x80000000, u32::MAX] {
            assert_eq!(htc_error_from_stream_engine(value), 319);
        }
    }

    #[test]
    fn wire_statuses_through_each_checked_handler_and_stop_restore() {
        // (raw wire, parser result, ordinary handler Stream Engine status).
        let cases = [
            (0, 0, 0),
            (0x20000402, 7, 1),
            (0x20000407, 11, 10),
            (0x2000040a, 8, 1),
            (0x20000500, 9, 3),
            (0x20000501, 10, 3),
            (0x20000502, 11, 10),
            (0x20000503, 12, 1),
            (0x20000504, 13, 3),
            (0x20000505, 14, 11),
            (0x20000506, 15, 3),
            (0x20000507, 16, 1),
            (0x20000508, 17, 9),
            (0x20000509, 18, 2),
            (0x20000510, 19, 1),
            (0x20000511, 11, 10),
            (0x20000512, 11, 10),
            (0x20000513, 11, 10),
            (0x20000514, 11, 10),
            (0x20000515, 20, 1),
            (0x20000516, 21, 1),
            (0xffffffff, 2, 1),
            (0x2000050a, 2, 1),
            (0x2000050f, 2, 1),
            (0x20000517, 2, 1),
        ];
        for (wire, parser, ordinary) in cases {
            assert_eq!(parser_error(wire), parser);
            assert_eq!(
                htc_error_from_stop_restore_response(wire),
                htc_error_from_stream_engine(ordinary)
            );
            for opcode in [1010, 1020, 1030, 1031, 1060, 1070, 1080, 1081, 1470] {
                let expected = match (opcode, wire) {
                    (1020, 0) => None,
                    (1010 | 1470, 0x20000508) => Some(8),
                    _ => Some(ordinary),
                };
                assert_eq!(
                    stream_error_from_calibration_response(opcode, wire),
                    Ok(expected)
                );
                assert_eq!(
                    htc_error_from_calibration_response(opcode, wire),
                    Ok(expected.map(htc_error_from_stream_engine))
                );
            }
        }
    }

    #[test]
    fn unverified_handlers_never_supply_a_mapped_status() {
        for opcode in [0, 1032, 1071, 1100, 1110, 1471, u32::MAX] {
            for wire in [0, 0x20000508] {
                assert_eq!(
                    htc_error_from_calibration_response(opcode, wire),
                    Err(UnsupportedOpcode)
                );
            }
        }
    }
}
