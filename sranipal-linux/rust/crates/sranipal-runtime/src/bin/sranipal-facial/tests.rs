use super::*;
use sranipal_runtime::facial::Versions;
fn opts(extra: &[&str]) -> Result<Option<Options>> {
    parse(
        [
            "--assets",
            "/absent-assets",
            "--frame-dir",
            "/absent-output",
        ]
        .iter()
        .chain(extra)
        .map(|s| s.to_string()),
    )
}
#[test]
fn explicit_mode_and_strict_values_required_before_io() {
    for args in [
        vec![],
        vec!["--live", "--replay", "/x"],
        vec!["--replay", "/x", "--configure-facial-sensor"],
        vec!["--replay", "/x", "--packing", "query-uvc"],
        vec!["--live", "--hold-last-ms", "10"],
        vec!["--live", "--duration", "NaN"],
        vec!["--live", "--timeout", "0"],
        vec!["--live", "--timeout", "inf"],
        vec!["--live", "--version", "3"],
        vec!["--live", "--device"],
        vec!["--live", "--live"],
        vec![
            "--live",
            "--configure-facial-sensor",
            "--enable-facial-stream",
        ],
        vec!["--replay", "/x", "--replay-fps", "0.001"],
        vec!["--replay", "/x", "--hold-last-ms", "5001"],
        vec!["--live", "--reconnect-attempts", "10001"],
        vec!["--live", "--retry-interval", "61"],
        vec!["--live", "--anything"],
        vec!["--live", "--help"],
    ] {
        assert!(opts(&args).is_err(), "{args:?}");
    }
}
#[test]
fn help_is_pure_and_modes_default_to_both_versions() {
    assert!(parse(["--help".to_owned()].into_iter()).unwrap().is_none());
    for mode in [vec!["--live"], vec!["--replay", "/recording"]] {
        let o = opts(&mode).unwrap().unwrap();
        assert_eq!(o.versions, Versions::Both);
        assert!(matches!(o.packing, Packing::Native));
        assert_eq!(o.reconnect, None);
    }
    let o = opts(&["--live", "--configure-facial-sensor"])
        .unwrap()
        .unwrap();
    assert!(matches!(o.packing, Packing::Query));
}
#[test]
fn control_permission_and_processing_failures_are_not_retried() {
    for kind in [
        Kind::Sensor,
        Kind::Packing,
        Kind::UvcIo,
        Kind::Invalid,
        Kind::Ambiguous,
        Kind::Unconfirmed,
    ] {
        assert!(!retryable(&Error::Camera(sranipal_v4l2::Error {
            kind,
            errno: 0
        })));
    }
    for errno in [libc::EPERM, libc::EACCES] {
        assert!(!retryable(&Error::Camera(sranipal_v4l2::Error {
            kind: Kind::Io,
            errno
        })));
    }
    assert!(!retryable(&Error::Invalid("prediction")));
    assert!(retryable(&Error::Camera(sranipal_v4l2::Error {
        kind: Kind::Io,
        errno: libc::ENODEV
    })));
}

#[test]
fn reconnect_retries_only_the_requested_number_of_opens() {
    let options = opts(&[
        "--live",
        "--reconnect-attempts",
        "2",
        "--retry-interval",
        "0.000001",
    ])
    .unwrap()
    .unwrap();
    let mut count = 0;
    let missing = || {
        Error::Camera(sranipal_v4l2::Error {
            kind: Kind::NotFound,
            errno: 0,
        })
    };
    assert!(retry_open::<()>(&options, None, &mut count, || Err(missing())).is_err());
    assert_eq!(count, 2);
    let mut count = 0;
    let options = opts(&["--live", "--reconnect", "--retry-interval", "0.000001"])
        .unwrap()
        .unwrap();
    let mut failures = 3;
    let value = retry_open(&options, None, &mut count, || {
        if failures == 0 {
            return Ok(17);
        }
        failures -= 1;
        Err(missing())
    })
    .unwrap();
    assert_eq!((value, count), (17, 4));
    let before = count;
    assert!(retry_open::<()>(&options, None, &mut count, || Err(Error::Invalid("fatal"))).is_err());
    assert_eq!(count, before + 1);
    assert!(matches!(
        retry_open::<()>(&options, Some(Instant::now()), &mut count, || panic!(
            "expired"
        )),
        Err(Error::Closed)
    ));
}

#[test]
fn reconnect_waits_for_a_unique_node_of_the_original_tracker() {
    let options = opts(&[
        "--live",
        "--reconnect-attempts",
        "3",
        "--retry-interval",
        "0.000001",
    ])
    .unwrap()
    .unwrap();
    let original = Candidate {
        node: "/dev/video2".into(),
        interface: "/fixture/1-2:1.0".into(),
        usb_id: Some("0bb4:0321".into()),
        name: "HTC Multimedia Camera".into(),
        index: None,
        serial: Some(b"original".to_vec()),
        sysfs: "/fixture".into(),
    };
    let camera = |node: &str, serial: &[u8]| discovery::Camera {
        priority: 0,
        candidate: Candidate {
            node: node.into(),
            serial: Some(serial.to_vec()),
            ..original.clone()
        },
    };
    let cameras = [
        camera("/dev/video2", b"unrelated"),
        camera("/dev/video8", b"original"),
        camera("/dev/video9", b"original"),
    ];
    let mut scans = [&cameras[..1], &cameras[..], &cameras[..2]].into_iter();
    let mut attempts = 0;
    let node = retry_open(&options, None, &mut attempts, || {
        let scan = scans.next().expect("unexpected rescan");
        let index = discovery::select(scan, Choice::Reconnect(&original), |candidate| {
            assert_eq!(candidate.serial, original.serial);
            Ok(Some(true))
        })?;
        Ok(scan[index].candidate.node.clone())
    })
    .unwrap();
    assert_eq!(attempts, 3);
    assert_eq!(node, "/dev/video8");

    // Permanently indistinguishable nodes cannot consume more than the retry budget.
    let mut attempts = 0;
    let result = retry_open(&options, None, &mut attempts, || {
        Ok(discovery::select(
            &cameras,
            Choice::Reconnect(&original),
            |_| Ok(Some(true)),
        )?)
    });
    assert!(matches!(result, Err(Error::Camera(e)) if e.kind == Kind::Ambiguous));
    assert_eq!(attempts, 3);
}

#[test]
fn invalid_usb_ids_and_device_selectors_are_rejected_in_replay() {
    for bad in ["0bb4:032", "12345abcd", "0bb4:032z", "12:34abcd"] {
        assert!(opts(&["--live", "--usb-id", bad]).is_err());
    }
    let o = opts(&[
        "--live",
        "--device-wait",
        "10",
        "--usb-id",
        "0BB4:0321",
        "--reconnect",
        "--hosted-input",
    ])
    .unwrap()
    .unwrap();
    assert_eq!(o.usb_id.as_deref(), Some("0bb4:0321"));
    assert!(o.hosted_input);
    assert_eq!(o.device_wait, Duration::from_secs(10));
    for arg in [
        vec!["--reconnect"],
        vec!["--usb-id", "0bb4:0321"],
        vec!["--device-wait", "2"],
        vec!["--wait-for-first-camera"],
    ] {
        let mut replay = vec!["--replay", "recording"];
        replay.extend(arg);
        assert!(opts(&replay).is_err());
    }
}

#[test]
fn first_camera_wait_only_extends_empty_inventory() {
    let o = opts(&[
        "--live",
        "--wait-for-first-camera",
        "--device-wait",
        "0.001",
    ])
    .unwrap()
    .unwrap();
    let candidate = Candidate {
        node: "/dev/video2".into(),
        interface: "/sys/fixture".into(),
        usb_id: None,
        name: "HTC Multimedia Camera".into(),
        index: None,
        serial: None,
        sysfs: "/sys".into(),
    };
    let mut scans = 0;
    let found = select_initial(&o, Some(Instant::now() + Duration::from_secs(2)), || {
        scans += 1;
        Ok((scans == 2).then(|| candidate.clone()))
    })
    .unwrap();
    assert_eq!(found, Some(candidate));
    assert_eq!(scans, 2);

    for (kind, errno) in [
        (Kind::NotFound, 0),
        (Kind::Identity, 0),
        (Kind::Io, libc::EACCES),
        (Kind::Ambiguous, 0),
        (Kind::Unconfirmed, 0),
    ] {
        let mut scans = 0;
        let error = select_initial(&o, Some(Instant::now() + Duration::from_secs(1)), || {
            scans += 1;
            Err(Error::Camera(sranipal_v4l2::Error { kind, errno }))
        })
        .unwrap_err();
        assert!(matches!(error, Error::Camera(e) if e.kind == kind && e.errno == errno));
        if kind != Kind::NotFound {
            assert_eq!(scans, 1);
        }
    }

    assert!(
        select_initial(&o, Some(Instant::now() + Duration::from_millis(5)), || Ok(
            None
        ))
        .unwrap()
        .is_none()
    );
    assert!(opts(&["--live", "--wait-for-first-camera", "--device", "/nope"]).is_err());
}
