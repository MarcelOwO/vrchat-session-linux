use super::*;
use serde_json::json;

fn scalar(tag: u8, value: u32) -> Vec<u8> {
    let mut wire = vec![tag, 0, 0, 0, 4];
    wire.extend(value.to_be_bytes());
    wire
}

fn string(value: &[u8]) -> Vec<u8> {
    let len = value.len() as u32;
    let mut wire = vec![20];
    wire.extend((len + 4).to_be_bytes());
    wire.extend(len.to_be_bytes());
    wire.extend(value);
    wire
}

fn unit(serial: &[u8]) -> Vec<u8> {
    [
        string(serial),
        string(b"model"),
        string(b"line"),
        string(b"2.41"),
    ]
    .concat()
}

fn fields(entries: &[(u32, &[u8])]) -> Vec<u8> {
    let mut out = Vec::new();
    for (id, text) in entries {
        out.extend(scalar(5, 0x22710));
        out.extend(scalar(2, *id));
        out.extend(string(text));
    }
    out
}

fn valid_unit(discover: bool) -> StartupMetadata {
    let mut owner = StartupMetadata::new(0x10004, Some("unit"), discover).unwrap();
    assert_eq!(owner.next_opcode(), Some(UNIT));
    let info = owner.accept(UNIT, &unit(b"unit\0bad\xffsuffix")).unwrap();
    assert_eq!(
        serde_json::to_value(info).unwrap(),
        json!({"serial":"unit","model":"model","line":"line","firmware":"2.41"})
    );
    assert_eq!(owner.next_opcode(), Some(PROPERTIES));
    owner
}

#[test]
fn named_properties_state_observations_and_optional_catalogue() {
    let mut owner = valid_unit(true);
    let long = [0xfc; 70];
    let payload = fields(&[
        (7, b"false"),
        (1, b"true"),
        (5, b"false"),
        (3, b"platform"),
        (4, b"sub"),
        (8, &long),
        (9, b"id"),
        (10, b"vers"),
        (11, b"date"),
        (20, b"ignored"),
        (0, b"old"),
        (0, b"last\0new"),
    ]);
    let properties = owner.accept(PROPERTIES, &payload).unwrap();
    let json = serde_json::to_string(&properties).unwrap();
    assert!(json.starts_with(
        r#"{"field_7":false,"field_1":true,"field_5":false,"platform_type":"platform""#
    ));
    assert!(json.ends_with(r#""integration_type":"last"}"#));
    assert_eq!(
        serde_json::to_value(properties).unwrap(),
        json!({
            "field_7":false,"field_1":true,"field_5":false,"platform_type":"platform",
            "sub_platform_type":"sub","lot_id":"ü".repeat(64),"integration_id":"id",
            "calibration_version":"vers","calibration_date":"date","integration_type":"last"
        })
    );
    assert_eq!(owner.next_opcode(), Some(STATE));
    let state = owner
        .accept(
            STATE,
            &fields(&[
                (1, b"true"),
                (7, b"0xff"),
                (3, b"true"),
                (3, b"false"),
                (99, b"\xff"),
            ]),
        )
        .unwrap();
    assert_eq!(
        serde_json::to_value(state).unwrap(),
        json!({
            "fields":[[1,"true"],[7,"0xff"],[3,"true"],[3,"false"],[99,"ÿ"]],
            "power_save_active":true,"device_paused":false,"calibration_active":null
        })
    );
    assert_eq!(owner.next_opcode(), Some(STREAM_TYPES));
    let mut wire = [scalar(5, 0x30100), scalar(2, 16)].concat();
    for id in [0x505, 0xaaa] {
        wire.extend(scalar(5, 0x41389));
        wire.extend(scalar(2, id));
        wire.extend(string(b"wearable\0x"));
        wire.extend(string(b"\xff"));
        wire.extend(scalar(2, 7));
    }
    let catalogue = owner.accept(STREAM_TYPES, &wire).unwrap();
    assert_eq!(
        serde_json::to_value(catalogue).unwrap(),
        json!([
            {"wire_id":0x505,"platform_type":5,"value":7,"text_1":"wearable","text_2":"ÿ"},
            {"wire_id":0xaaa,"platform_type":0,"value":7,"text_1":"wearable","text_2":"ÿ"}
        ])
    );
    assert_eq!(owner.next_opcode(), None);
    assert!(matches!(
        owner.accept(STREAM_TYPES, &wire),
        Err(MetadataError::UnexpectedOpcode { expected: None, .. })
    ));
}

#[test]
fn no_catalogue_and_out_of_order_reply_preserves_the_request() {
    let mut owner = valid_unit(false);
    assert_eq!(
        owner.accept(STATE, b""),
        Err(MetadataError::UnexpectedOpcode {
            expected: Some(PROPERTIES),
            actual: STATE
        })
    );
    owner.accept(PROPERTIES, &fields(&[(0, b"")])).unwrap();
    let body = fields(&[(8, b"false")]);
    let state = owner.accept(STATE, &body).unwrap();
    assert_eq!(
        serde_json::to_value(state).unwrap(),
        json!({
            "fields":[[8,"false"]],"power_save_active":null,"device_paused":null,"calibration_active":false
        })
    );
    assert_eq!(owner.next_opcode(), None);
}

#[test]
fn identity_binding_precedes_version_gate_and_retains_valid_unit_in_error() {
    for serial in ["", "u\0n", "ü", &"a".repeat(MAX_UNIT + 1)] {
        assert!(matches!(
            StartupMetadata::new(0x10008, Some(serial), false),
            Err(MetadataError::InvalidExpectedSerial)
        ));
    }
    let mut owner = StartupMetadata::new(0x10003, Some("unit"), false).unwrap();
    assert_eq!(
        owner.clone().accept(UNIT, &unit(b"")),
        Err(MetadataError::EmptySerial)
    );
    assert_eq!(
        owner.clone().accept(UNIT, &unit(b"other")),
        Err(MetadataError::SerialMismatch)
    );
    assert!(matches!(owner.accept(UNIT, &unit(b"unit")),
        Err(MetadataError::UnsupportedVersion { version:0x10003, unit }) if unit.serial=="unit"));
    assert_eq!(owner.next_opcode(), None);
}

#[test]
fn malformed_field_or_missing_required_property_fails_the_session() {
    let mut owner = valid_unit(true);
    assert_eq!(
        owner.clone().accept(
            PROPERTIES,
            &fields(&[(0, b"ok"), (5, b"TRUE"), (5, b"true")])
        ),
        Err(MetadataError::InvalidPropertyBoolean(5))
    );
    assert_eq!(
        owner
            .clone()
            .accept(PROPERTIES, &fields(&[(99, b"unknown")])),
        Err(MetadataError::MissingIntegrationType)
    );
    assert!(matches!(
        owner.clone().accept(PROPERTIES, b"\x01"),
        Err(MetadataError::Codec(_))
    ));
    owner.accept(PROPERTIES, &fields(&[(0, b"VR")])).unwrap();
    for field in [0, 1, 2, 3, 8] {
        let mut invalid = owner.clone();
        assert_eq!(
            invalid.accept(STATE, &fields(&[(field, b"1")])),
            Err(MetadataError::Codec(control::Error::Boolean))
        );
        assert_eq!(invalid.next_opcode(), None);
    }
    assert_eq!(
        owner.clone().accept(STATE, &fields(&[(7, b"\xff")])),
        Err(MetadataError::Codec(control::Error::Ascii))
    );
    owner.accept(STATE, b"").unwrap();
    assert!(matches!(
        owner.accept(STREAM_TYPES, b"bad"),
        Err(MetadataError::Codec(_))
    ));
    assert_eq!(owner.next_opcode(), None);
}
