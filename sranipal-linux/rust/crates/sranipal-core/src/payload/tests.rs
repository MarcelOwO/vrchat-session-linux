use super::*;

#[test]
fn fixed_rounding_and_all_truncations() {
    // field 6 Q16 = 16777217 rounds to 16777216 before the scale.
    let bytes = [
        5, 0, 0, 0, 4, 0, 1, 0x0b, 0xb8, 5, 0, 0, 0, 4, 0, 2, 0x0b, 0xb9, 2, 0, 0, 0, 4, 0, 0, 0,
        6, 3, 0, 0, 0, 4, 1, 0, 0, 1,
    ];
    assert_eq!(
        decode(Kind::Wearable, &bytes).unwrap(),
        vec![Field {
            id: 6,
            value: Value::Scalar(256.0)
        }]
    );
    for n in 0..bytes.len() {
        assert!(decode(Kind::Wearable, &bytes[..n]).is_err());
    }
    let mut trailing = bytes.to_vec();
    trailing.push(0);
    assert!(decode(Kind::Wearable, &trailing).is_err());
}

#[test]
fn canonical_preserves_order_metadata_and_float_bits() {
    let fields = vec![
        Field {
            id: 8,
            value: Value::Regions(
                77,
                vec![Region {
                    first: 1,
                    x: -0.0,
                    y: 0.5,
                    remaining: [1, 2, 3, 4, 5, 6],
                }],
            ),
        },
        Field {
            id: 15,
            value: Value::Blob(vec![4, 3, 2, 1]),
        },
        Field {
            id: 15,
            value: Value::Blob(vec![]),
        },
    ];
    let bytes = pack_fields(&fields).unwrap();
    let result = unpack_fields(Kind::Image, &bytes).unwrap();
    assert_eq!(pack_fields(&result).unwrap(), bytes);
    let collection = image_collection(&result).unwrap();
    assert!(collection.blob.is_empty());
    assert_eq!(&collection.record[0x28..0x2c], &0x80000000u32.to_le_bytes());
    assert_eq!(&collection.record[0x5a0..0x5a8], &[0; 8]);
}

#[test]
fn invalid_canonical_sizes_and_types_are_rejected() {
    for bytes in [
        vec![],
        vec![255; 4],
        vec![1, 0, 0, 0, 1, 0, 0, 0, 255, 255, 255, 255],
        vec![0; 5],
    ] {
        assert!(unpack_fields(Kind::Wearable, &bytes).is_err());
    }
    assert!(wearable_record(&[Field {
        id: 2,
        value: Value::U32(3)
    }])
    .is_err());
    assert!(image_collection(&[Field {
        id: 14,
        value: Value::Blob(vec![])
    }])
    .is_err());
}

#[test]
fn foveated_invalid_enum_keeps_preceding_store_and_callback_initial() {
    let fields = [
        Field {
            id: 2,
            value: Value::U32(2),
        },
        Field {
            id: 2,
            value: Value::U32(3),
        },
    ];
    let mut record = foveated_record(&fields).unwrap();
    assert_eq!(&record[8..12], &2u32.to_le_bytes());
    record[8..12].copy_from_slice(&3u32.to_le_bytes());
    let callback = foveated_callback(&record, [0x5a; 52]);
    assert_eq!(&callback[8..12], &[0x5a; 4]);
    assert_eq!(&callback[12..36], &[0; 24]);
}

#[test]
fn pixel_sampling_checks_overflow_and_last_sample() {
    let mut data = vec![0; 40000];
    data[39999] = 41;
    let region = LimitedRegion {
        eye: 0,
        width: 200,
        height: 200,
        stride: 200,
        offset: 201,
        bits: 8,
    };
    let output = sample_region(&data, region).unwrap();
    assert_eq!(output[9999], 41);
    assert!(sample_region(
        &data,
        LimitedRegion {
            offset: 202,
            ..region
        }
    )
    .is_err());
    assert!(sample_region(
        &data,
        LimitedRegion {
            stride: u64::MAX,
            ..region
        }
    )
    .is_err());
    assert!(sample_region(
        &data,
        LimitedRegion {
            offset: u64::MAX,
            ..region
        }
    )
    .is_err());
}

#[test]
fn limited_images_require_explicit_fields_and_supported_geometry() {
    let fields = vec![
        Field {
            id: 1,
            value: Value::U64(100),
        },
        Field {
            id: 2,
            value: Value::U32(8),
        },
        Field {
            id: 4,
            value: Value::U32(7),
        },
        Field {
            id: 8,
            value: Value::Regions(
                0,
                vec![Region {
                    first: 1,
                    x: 0.0,
                    y: 0.0,
                    remaining: [0, 0, 200, 200, 200, 0],
                }],
            ),
        },
        Field {
            id: 15,
            value: Value::Blob(vec![33; 40000]),
        },
    ];
    let image = limited_image(&fields).unwrap();
    assert_eq!((image.eye, image.sequence, image.timestamp), (1, 7, 100));
    assert_eq!(image.pixels, [33; 10000]);
    assert!(limited_image(&fields[1..]).is_err());
}
