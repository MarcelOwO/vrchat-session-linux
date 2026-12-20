use super::*;
use serde_json::json;

// Exact records written by CalibrationArchive.save. The v2 checksum encodes
// the UTF-8 byte count even though the identity length limit is in characters.
const V1_RECORD: &str = concat!(
    r#"{"blob_base64": "YQ==", "device_identity": "vive", "format": "sranipal-linux-calibration-v1", "sha256": "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb"}"#,
    "\n"
);
const V2_RECORD: &str = concat!(
    r#"{"blob_base64": "AP8QYQ==", "device_identity": "\u00f8\ud83d\ude3a/\u007f\u0000\b\n\t\"\\", "format": "sranipal-linux-calibration-v2", "profile_id": 4294967295, "sha256": "704d4aafbc27a89f52d35c2408bc8896016ceb1190b5172488f5687b69efde78"}"#,
    "\n"
);

#[test]
fn python_records_round_trip_exactly() {
    let legacy = Archive::decode(V1_RECORD.as_bytes()).unwrap();
    assert_eq!(legacy.profile_id(), None);
    assert_eq!(legacy.blob(), b"a");
    assert_eq!(legacy.device_identity(), "vive");
    assert!(legacy.require_bound().is_err());
    assert!(legacy.check_identity("VIVE").is_err());
    assert_eq!(legacy.encode(), V1_RECORD.as_bytes());

    let bound = Archive::decode(V2_RECORD.as_bytes()).unwrap();
    assert_eq!(bound.profile_id(), Some(u32::MAX));
    assert_eq!(bound.blob(), [0, 255, 16, b'a']);
    assert_eq!(bound.device_identity(), "ø😺/\u{7f}\0\x08\n\t\"\\");
    bound.require_bound().unwrap();
    assert_eq!(bound.encode(), V2_RECORD.as_bytes());
}

#[test]
fn old_text_encodings_and_reordered_keys_read_the_same_record() {
    // Include an unescaped astral character so UTF-16 actually needs a pair.
    let record = V2_RECORD.replace("\\ud83d\\ude3a", "😺");
    let expected = Archive::decode(V2_RECORD.as_bytes()).unwrap();
    let encodings = [
        (&[0xef, 0xbb, 0xbf][..], record.as_bytes().to_vec()),
        (
            &[0xff, 0xfe],
            record.encode_utf16().flat_map(u16::to_le_bytes).collect(),
        ),
        (
            &[0xfe, 0xff],
            record.encode_utf16().flat_map(u16::to_be_bytes).collect(),
        ),
        (
            &[0xff, 0xfe, 0, 0],
            record
                .chars()
                .flat_map(|c| (c as u32).to_le_bytes())
                .collect(),
        ),
        (
            &[0, 0, 0xfe, 0xff],
            record
                .chars()
                .flat_map(|c| (c as u32).to_be_bytes())
                .collect(),
        ),
    ];
    for (bom, bytes) in encodings {
        assert_eq!(Archive::decode(&bytes).unwrap(), expected);
        assert_eq!(Archive::decode(&[bom, &bytes].concat()).unwrap(), expected);
    }
    let data: Value = serde_json::from_str(V2_RECORD).unwrap();
    assert_eq!(
        Archive::decode(data.to_string().as_bytes()).unwrap(),
        expected
    );
}

#[test]
fn strict_base64_and_duplicate_key_compatibility() {
    let parse = |data: &str| Archive::decode(V1_RECORD.replace("YQ==", data).as_bytes());
    assert_eq!(parse("YR==").unwrap().blob(), b"a"); // Python accepts unused trailing bits.
    for bad in ["YQ", "YQ===", " YQ==", "YQ==\\n", "YQ==YQ==", "!!==", ""] {
        assert!(parse(bad).is_err(), "{bad:?}");
    }
    let repeated = V1_RECORD.replacen('{', "{\"blob_base64\": \"bad\",", 1);
    assert_eq!(
        Archive::decode(repeated.as_bytes()).unwrap().encode(),
        V1_RECORD.as_bytes()
    );
}

#[test]
fn reject_field_shape_and_tampering_including_id_or_serial() {
    let data: Value = serde_json::from_str(V2_RECORD).unwrap();
    for (key, bad) in [
        ("profile_id", json!(null)),
        ("profile_id", json!(true)),
        ("profile_id", json!(-1)),
        ("profile_id", json!(4294967296u64)),
        ("profile_id", json!(1.0)),
        ("profile_id", json!(3)),
        ("device_identity", json!("different")),
        ("format", json!(V1)),
        ("additional", json!(0)),
        ("blob_base64", json!("YQ==")),
        ("sha256", json!("invalid")),
    ] {
        let mut changed = data.clone();
        changed[key] = bad;
        assert!(
            Archive::decode(changed.to_string().as_bytes()).is_err(),
            "{key}"
        );
    }
    for key in [
        "device_identity",
        "blob_base64",
        "format",
        "profile_id",
        "sha256",
    ] {
        let mut changed = data.clone();
        changed.as_object_mut().unwrap().remove(key);
        assert!(
            Archive::decode(changed.to_string().as_bytes()).is_err(),
            "{key}"
        );
    }
    for malformed_text in [
        &[0xff, 0xfe, 123][..],
        &[0, 0, 0xfe, 0xff, 0, 0x11, 0, 0],
        &[0xfe, 0xff, 0xd8, 0x00],
        &[0xff],
    ] {
        assert!(Archive::decode(malformed_text).is_err());
    }
}

#[test]
fn bounds_count_unicode_characters_and_exact_payload_size() {
    let serial = "😀".repeat(512);
    let maximum = Archive::new(serial.clone(), vec![0xf2; MAX_BLOB_BYTES], Some(0)).unwrap();
    assert_eq!(Archive::decode(&maximum.encode()).unwrap(), maximum);
    assert!(Archive::new(format!("{serial}x"), vec![1], None).is_err());
    assert!(Archive::new(String::new(), vec![1], None).is_err());
    assert!(Archive::new("v".into(), vec![], Some(0)).is_err());
    assert!(Archive::new("v".into(), vec![0; MAX_BLOB_BYTES + 1], Some(0)).is_err());
    assert!(Archive::decode(&vec![b' '; MAX_ARCHIVE_BYTES + 1]).is_err());
}

fn setpm(metadata: &[u8], id: u32, blob: &[u8]) -> Vec<u8> {
    let mut output = (metadata.len() as u32).to_le_bytes().to_vec();
    output.extend_from_slice(metadata);
    output.extend_from_slice(&((4 + blob.len()) as u32).to_le_bytes());
    output.extend_from_slice(&id.to_le_bytes());
    output.extend_from_slice(blob);
    output
}

#[test]
fn windows_metadata_id_and_payload_are_independent() {
    let bytes = setpm(&[1, 0, 255], 0x81234567, &[0, 9, 255]);
    let record = WindowsProfile::decode(&bytes, "unit-A").unwrap();
    assert_eq!(record.metadata, [1, 0, 255]);
    assert_eq!(record.profile_id, 0x81234567);
    assert_eq!(record.archive.blob(), [0, 9, 255]);
    assert_eq!(record.archive.profile_id(), None);
    assert_eq!(record.archive.device_identity(), "unit-A");
    for prefix in 0..bytes.len() {
        assert!(WindowsProfile::decode(&bytes[..prefix], "unit-A").is_err());
    }
    let mut trailing = bytes;
    trailing.push(0);
    assert!(WindowsProfile::decode(&trailing, "unit-A").is_err());
    for bad in [
        setpm(&[], 0, b"ok"),
        setpm(&[2], 7, b"ok"),
        setpm(&[1], 0, b""),
    ] {
        assert!(WindowsProfile::decode(&bad, "unit-A").is_err());
    }
    let maximum = setpm(&vec![1; MAX_METADATA], u32::MAX, &vec![0; MAX_BLOB_BYTES]);
    assert_eq!(
        WindowsProfile::decode(&maximum, "unit-A")
            .unwrap()
            .archive
            .blob()
            .len(),
        MAX_BLOB_BYTES
    );
    assert!(WindowsProfile::decode(&setpm(&vec![1; MAX_METADATA + 1], 0, b"a"), "unit-A").is_err());
    assert!(
        WindowsProfile::decode(&setpm(&[1], 0, &vec![0; MAX_BLOB_BYTES + 1]), "unit-A").is_err()
    );
}

#[test]
fn startup_and_stop_handle_missing_zero_and_saved_id_differently() {
    assert_eq!(startup_action(0, 0), StartupAction::Unchanged);
    assert_eq!(startup_action(1, 0), StartupAction::StartStop);
    assert_eq!(startup_action(0, 1), StartupAction::Apply);
    assert_eq!(startup_action(1, u32::MAX), StartupAction::Apply);
    assert_eq!(startup_action(u32::MAX, u32::MAX), StartupAction::Unchanged);
    assert_eq!(stop_restore(None, 0, None, None, None), Ok(false));
    assert!(stop_restore(None, 1, None, None, None).is_err());
    assert!(stop_restore(None, 0, Some("A"), Some(1), Some("A")).is_err());
    assert_eq!(stop_restore(Some(1), 0, None, None, None), Ok(false));
    assert_eq!(stop_restore(Some(1), 1, None, None, None), Ok(false));
    assert!(stop_restore(Some(1), 1, Some("A"), Some(2), Some("A")).is_err());
    assert!(stop_restore(Some(0), 1, None, None, Some("A")).is_err());
    assert!(stop_restore(Some(2), 1, Some("A"), Some(1), Some("B")).is_err());
    assert!(stop_restore(Some(2), 1, Some("A"), None, None).is_err());
    assert_eq!(
        stop_restore(Some(2), 1, Some("A"), Some(1), Some("A")),
        Ok(true)
    );
    assert_eq!(
        stop_restore(Some(2), 1, Some("A"), None, Some("A")),
        Ok(true)
    );
}
