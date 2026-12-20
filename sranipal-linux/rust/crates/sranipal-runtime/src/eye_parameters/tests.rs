use super::*;
use std::{
    fs::{self, Permissions},
    net::Shutdown,
    os::unix::fs::{symlink, DirBuilderExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
    thread,
};

pub(super) struct Dir(pub(super) PathBuf);

impl Dir {
    pub(super) fn new() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "sr-param-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }
}

impl Drop for Dir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn raw(root: &Path) -> UnixStream {
    let stream = UnixStream::connect(root.join(NAME)).unwrap();
    stream.set_read_timeout(Some(TIMEOUT)).unwrap();
    stream
}

fn read_result(stream: &mut UnixStream) -> (i32, u64) {
    let mut packet = [0; 12];
    stream.read_exact(&mut packet).unwrap();
    (
        i32::from_le_bytes(packet[..4].try_into().unwrap()),
        u64::from_le_bytes(packet[4..].try_into().unwrap()),
    )
}

#[test]
fn python_wire_fragments_share_one_owner_and_do_not_block_other_clients() {
    let root = Dir::new();
    let mut server = Server::bind(&root.0).unwrap();
    let mut factor: f64 = 0.007;
    let mut changes = 0;
    let mut apply = |request| {
        if let Request::Set(value) = request {
            factor = value;
            changes += 1;
        }
        Ok(factor)
    };
    let mut setter = raw(&root.0);
    // struct.pack('<8sId', b'SRPARAM1', 2, negative_nan_with_payload).
    let set = *b"SRPARAM1\x02\0\0\0\x42\0\0\0\0\0\xf8\xff";
    setter.write_all(&set[..19]).unwrap();
    server.service(&mut apply).unwrap();
    let mut getter = raw(&root.0);
    getter
        .write_all(b"SRPARAM1\x01\0\0\0\0\0\0\0\0\0\0\0")
        .unwrap();
    server.service(&mut apply).unwrap();
    assert_eq!(read_result(&mut getter), (0, 0.007_f64.to_bits()));
    setter.write_all(&set[19..]).unwrap();
    setter.shutdown(Shutdown::Write).unwrap();
    server.service(&mut apply).unwrap();
    assert_eq!(read_result(&mut setter), (0, 0xfff8_0000_0000_0042));
    assert_eq!(changes, 1);
    assert_eq!(factor.to_bits(), 0xfff8_0000_0000_0042);
    assert!(server.peers.is_empty());
}

#[test]
fn rejects_abandoned_invalid_and_unsupported_requests_without_applying() {
    let root = Dir::new();
    let mut server = Server::bind(&root.0).unwrap();
    let mut lost = raw(&root.0);
    lost.write_all(&Request::Set(0.1).encode()).unwrap();
    drop(lost);
    server
        .service(|_| panic!("applied an abandoned request"))
        .unwrap();
    let get = Request::Get.encode();
    let mut magic = get;
    magic[7] = b'X';
    let mut unsupported = get;
    unsupported[8] = 42;
    for (packet, status) in [
        (magic, INVALID),
        (unsupported, INVALID),
        (Request::Set(f64::INFINITY).encode(), INVALID),
        (Request::Set(-1.).encode(), INVALID),
        (Request::Set(1.1).encode(), INVALID),
    ] {
        let mut client = raw(&root.0);
        client.write_all(&packet).unwrap();
        server
            .service(|_| panic!("applied invalid request"))
            .unwrap();
        assert_eq!(read_result(&mut client), (status, 0));
    }
}

#[test]
fn sdk_lifecycle_wire_pins_generation_state_camera_and_link() {
    for generation in [0, 1, HostedState::MAX_GENERATION] {
        for phase in [
            Some(ModuleState::Created),
            Some(ModuleState::Initialized),
            Some(ModuleState::Running),
            Some(ModuleState::Stopped),
            Some(ModuleState::Released),
            None,
        ] {
            if generation == 0 && phase.is_some() {
                continue;
            }
            for (camera_running, linked) in
                [(false, false), (false, true), (true, false), (true, true)]
            {
                let state = HostedState {
                    generation,
                    state: phase,
                    camera_running,
                    linked,
                };
                for (version, operation) in [(Version::V1, 10u32), (Version::V2, 11)] {
                    let req = Request::Hosted(version, state);
                    let wire = req.encode();
                    assert_eq!(wire[8..12], operation.to_le_bytes());
                    assert_eq!(Request::decode(&wire), Ok(req));
                    assert!(req.valid_result(state.acknowledgement()));
                    assert!(!req.valid_result(state.acknowledgement() + 1.));
                }
            }
        }
    }
    for invalid in [
        6.,
        7.,
        0.75,
        -1.,
        (1u64 << 53) as f64,
        f64::NAN,
        f64::INFINITY,
    ] {
        let mut wire = Request::Get.encode();
        wire[8..12].copy_from_slice(&10u32.to_le_bytes());
        wire[12..].copy_from_slice(&invalid.to_le_bytes());
        assert_eq!(Request::decode(&wire), Err(INVALID));
    }
}

#[test]
fn camera_control_wire_distinguishes_lifecycle_explicit_set_and_idempotent_restore() {
    let state = HostedState {
        generation: 42,
        state: Some(ModuleState::Stopped),
        camera_running: false,
        linked: false,
    };
    let request = Request::HostedCamera(state);
    assert_eq!(Request::decode(&request.encode()), Ok(request));
    assert!(request.valid_result(state.acknowledgement()));
    for flag in [8u64, 16] {
        let mut bytes = request.encode();
        bytes[12..]
            .copy_from_slice(&((state.acknowledgement() as u64 | flag) as f64).to_le_bytes());
        assert_eq!(Request::decode(&bytes), Err(INVALID));
    }
    let nan = f64::from_bits(0x7ff8_0000_0000_0234);
    for (operation, req) in [
        (13, Request::HostedCameraGet),
        (14, Request::HostedCameraSet(nan)),
        (
            15,
            Request::RestoreHostedCamera {
                value: nan,
                explicit: false,
            },
        ),
        (
            16,
            Request::RestoreHostedCamera {
                value: nan,
                explicit: true,
            },
        ),
    ] {
        let bytes = req.encode();
        assert_eq!(
            u32::from_le_bytes(bytes[8..12].try_into().unwrap()),
            operation
        );
        assert_eq!(Request::decode(&bytes).unwrap().encode(), bytes);
        if operation >= 15 {
            assert!(req.valid_result(0.) && req.valid_result(1.));
            assert!(!req.valid_result(nan));
        } else if operation == 14 {
            assert!(req.valid_result(nan));
            assert!(!req.valid_result(f64::from_bits(nan.to_bits() + 1)));
        }
    }
}

#[test]
fn predictor_operations_require_their_own_version_value_and_reply() {
    let root = Dir::new();
    let request = Request::Predictor(Version::V1, PredictorCommand::SetBypass(true));
    assert_eq!(exchange(&root.0, request), Err(1023));
    let mut server = Server::bind(&root.0).unwrap();
    for (operation, version) in [(4u32, Version::V1), (5, Version::V2)] {
        for (offset, command, value) in [
            (0, PredictorCommand::SetBypass(false), 0.0),
            (0, PredictorCommand::SetBypass(true), 1.0),
            (2, PredictorCommand::Reset, 0.0),
            (4, PredictorCommand::Reinitialize, 0.0),
        ] {
            let request = Request::Predictor(version, command);
            let encoded = request.encode();
            assert_eq!(encoded[8..12], (operation + offset).to_le_bytes());
            assert_eq!(Request::decode(&encoded), Ok(request));
            let mut client = raw(&root.0);
            client.write_all(&encoded).unwrap();
            server
                .service(|received| {
                    assert_eq!(received, request);
                    Ok(value)
                })
                .unwrap();
            assert_eq!(read_result(&mut client), (0, value.to_bits()));
            // A mismatched Boolean cannot acknowledge another request's value.
            assert!(!request.valid_result(1.0 - value));
            for invalid in [f64::NAN, f64::INFINITY, -1., 0.25, 2.] {
                let mut packet = encoded;
                packet[12..].copy_from_slice(&invalid.to_le_bytes());
                assert_eq!(Request::decode(&packet), Err(INVALID));
            }
            if offset != 0 {
                let mut packet = encoded;
                packet[12..].copy_from_slice(&1_f64.to_le_bytes());
                assert_eq!(Request::decode(&packet), Err(INVALID));
            }
        }
    }
}

#[test]
fn bounds_partial_peers_then_services_waiting_request() {
    let root = Dir::new();
    let mut server = Server::bind(&root.0).unwrap();
    let stalled: Vec<_> = (0..MAX_CLIENTS).map(|_| raw(&root.0)).collect();
    server.service(|_| unreachable!()).unwrap();
    assert_eq!(server.peers.len(), MAX_CLIENTS);
    let mut next = raw(&root.0);
    next.write_all(&Request::Get.encode()).unwrap();
    server.service(|_| unreachable!()).unwrap();
    for peer in &mut server.peers {
        peer.deadline = Instant::now();
    }
    server.service(|_| unreachable!()).unwrap();
    server.service(|_| Ok(1.0)).unwrap();
    assert!(server.peers.is_empty());
    assert_eq!(read_result(&mut next), (0, 1.0_f64.to_bits()));
    for mut sock in stalled {
        assert_eq!(sock.read(&mut [0]).unwrap(), 0);
    }
}

#[test]
fn client_parses_fragmented_replies_payload_bits_and_statuses() {
    let root = Dir::new();
    let path = root.0.join(NAME);
    let listener = UnixListener::bind(&path).unwrap();
    fs::set_permissions(&path, Permissions::from_mode(0o600)).unwrap();
    thread::scope(|scope| {
        for (status, value, expected) in [
            (0_i32, 0x8000_0000_0000_0000, Ok(0x8000_0000_0000_0000)),
            (0, 0x7ff8_0000_0000_0037, Ok(0x7ff8_0000_0000_0037)),
            (0, 5.0_f64.to_bits(), Err(NO_DATA)),
            (INVALID, 0, Err(INVALID)),
            (NO_DATA, 0, Err(NO_DATA)),
            (-3, 0, Err(NO_DATA)),
        ] {
            let child = scope.spawn(|| exchange(&root.0, Request::Set(0.5)).map(f64::to_bits));
            let (mut peer, _) = listener.accept().unwrap();
            let mut packet = [0; 20];
            peer.read_exact(&mut packet).unwrap();
            assert_eq!(&packet, b"SRPARAM1\x02\0\0\0\0\0\0\0\0\0\xe0\x3f");
            peer.write_all(&status.to_le_bytes()).unwrap();
            peer.write_all(&value.to_le_bytes()).unwrap();
            assert_eq!(child.join().unwrap(), expected);
        }
    });
}

#[test]
fn no_or_stalled_producer_returns_no_data_and_preserves_endpoint_ownership() {
    let root = Dir::new();
    assert_eq!(exchange(&root.0, Request::Get), Err(NO_DATA));
    let mut original = Server::bind(&root.0).unwrap();
    assert!(Server::bind(&root.0).is_err());
    // A request that times out in the accept backlog must not apply later.
    let start = Instant::now();
    assert_eq!(exchange(&root.0, Request::Set(0.75)), Err(NO_DATA));
    assert!(start.elapsed() < Duration::from_secs(3));
    original
        .service(|_| panic!("applied a timed-out change"))
        .unwrap();
    fs::remove_file(root.0.join(NAME)).unwrap();
    fs::write(root.0.join(NAME), "replacement").unwrap();
    drop(original);
    assert!(Server::bind(&root.0).is_err());
    assert_eq!(fs::read(root.0.join(NAME)).unwrap(), b"replacement");
}

#[test]
fn rejects_symlink_or_writable_socket_directories_and_non_socket_paths() {
    let root = Dir::new();
    fs::create_dir(root.0.join("real")).unwrap();
    symlink(root.0.join("real"), root.0.join("alias")).unwrap();
    assert!(Server::bind(&root.0.join("alias")).is_err());
    let path = root.0.join("real").join(NAME);
    let listener = UnixListener::bind(&path).unwrap();
    symlink(path, root.0.join(NAME)).unwrap();
    assert_eq!(exchange(&root.0, Request::Get), Err(NO_DATA));
    assert!(Server::bind(&root.0).is_err());
    drop(listener);
    fs::set_permissions(&root.0, Permissions::from_mode(0o777)).unwrap();
    assert!(Server::bind(&root.0).is_err());
}

#[test]
fn calibration_needed_distinguishes_absence_stale_measurements_and_exact_booleans() {
    let root = Dir::new();
    assert_eq!(get_calibration_needed(&root.0), Err(1023));
    let path = root.0.join(NAME);
    let listener = UnixListener::bind(&path).unwrap();
    fs::set_permissions(&path, Permissions::from_mode(0o600)).unwrap();
    thread::scope(|scope| {
        for (status, value, expected) in [
            (0_i32, 0_f64, Ok(false)),
            (0, 1., Ok(true)),
            (NO_DATA, 0., Err(NO_DATA)),
            (0, 0.5, Err(NO_DATA)),
            (0, f64::NAN, Err(NO_DATA)),
        ] {
            let child = scope.spawn(|| get_calibration_needed(&root.0));
            let (mut peer, _) = listener.accept().unwrap();
            let mut packet = [0; 20];
            peer.read_exact(&mut packet).unwrap();
            assert_eq!(&packet, b"SRPARAM1\x03\0\0\0\0\0\0\0\0\0\0\0");
            peer.write_all(&status.to_le_bytes()).unwrap();
            peer.write_all(&value.to_le_bytes()).unwrap();
            assert_eq!(child.join().unwrap(), expected);
        }
        let child = scope.spawn(|| get_calibration_needed(&root.0));
        let (mut peer, _) = listener.accept().unwrap();
        let mut packet = [0; 20];
        peer.read_exact(&mut packet).unwrap();
        peer.write_all(&[0_u8; 7]).unwrap();
        drop(peer);
        assert_eq!(child.join().unwrap(), Err(NO_DATA));
    });
    drop(listener);
    assert_eq!(get_calibration_needed(&root.0), Err(1023));
    fs::remove_file(path).unwrap();
    let mut server = Server::bind(&root.0).unwrap();
    for (value, status) in [(Ok(1.), 0), (Ok(0.5), NO_DATA), (Err(NO_DATA), NO_DATA)] {
        let mut client = raw(&root.0);
        client
            .write_all(&Request::CalibrationNeeded.encode())
            .unwrap();
        server
            .service(|request| {
                assert_eq!(request, Request::CalibrationNeeded);
                value
            })
            .unwrap();
        assert_eq!(
            read_result(&mut client),
            (status, if status == 0 { 1.0_f64.to_bits() } else { 0 })
        );
    }
}
