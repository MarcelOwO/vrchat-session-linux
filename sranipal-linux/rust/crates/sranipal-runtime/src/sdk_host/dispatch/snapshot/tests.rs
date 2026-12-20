//! Exercise the exact bytes of the Linux extension through normal dispatch.
use super::super::{ClientState, Dispatch};
use sranipal_v4l2::sys::{Kernel, System};
use std::{
    fs,
    os::unix::fs::DirBuilderExt,
    path::Path,
    sync::atomic::{AtomicUsize, Ordering},
};

const PID: u32 = 37;
const OFFER: &[u8] = b"0.1.0-linux;SRSNAP1";
const SNAPSHOT: u16 = 0x4c53;
const SEQUENCE: u16 = 0x4089;

fn call(
    host: &Dispatch,
    client: &mut ClientState,
    pid: u32,
    command: u16,
    args: [u16; 3],
    body: &[u8],
) -> Vec<u8> {
    let mut packet = pid.to_le_bytes().to_vec();
    packet.extend(SEQUENCE.to_le_bytes());
    packet.extend(command.to_le_bytes());
    for arg in args {
        packet.extend(arg.to_le_bytes());
    }
    packet.extend(body);
    host.request(client, &packet, |_| 0).unwrap()
}

fn expected(code: i32, body: &[u8]) -> Vec<u8> {
    let mut packet = SEQUENCE.to_le_bytes().to_vec();
    packet.extend(code.to_le_bytes());
    packet.extend(body);
    packet
}

fn publish_at(root: &Path, name: &str, kind: u32, stamp: u64, body: &[u8]) {
    let mut record = b"SRLINUX1".to_vec();
    record.extend(kind.to_le_bytes());
    record.extend((body.len() as u32).to_le_bytes());
    record.extend(stamp.to_le_bytes());
    record.extend(body);
    fs::write(root.join(name), record).unwrap();
}

fn eye(size: usize) -> Vec<u8> {
    let mut body = vec![0; size];
    body[1] = 0xaa; // Retain uninitialized-by-spec SDK padding verbatim.
    body[4..8].copy_from_slice(&(-3_i32).to_le_bytes());
    body[8..12].copy_from_slice(&988_i32.to_le_bytes());
    body[36..40].copy_from_slice(&0.75_f32.to_le_bytes());
    body[216..220].copy_from_slice(&0.375_f32.to_le_bytes());
    if size >= 440 {
        body.copy_within(16..216, 240);
    }
    if size >= 240 + 224 + 20000 {
        body[440..444].copy_from_slice(&1.0_f32.to_le_bytes());
        for (i, pixel) in body[464..20464].iter_mut().enumerate() {
            *pixel = (i * 7 + 3) as u8;
        }
    }
    if size == 20584 {
        body[20464..20468].copy_from_slice(&0.3125_f32.to_le_bytes());
    }
    body
}

fn lip(preview: bool) -> Vec<u8> {
    let mut body = vec![0; if preview { 320248 } else { 248 }];
    body[..4].copy_from_slice(&(-41_i32).to_le_bytes());
    body[4..8].copy_from_slice(&123_i32.to_le_bytes());
    body[8..12].copy_from_slice(&0.625_f32.to_le_bytes());
    body[244..248].copy_from_slice(&0.125_f32.to_le_bytes());
    for (i, pixel) in body[248..].iter_mut().enumerate() {
        *pixel = (i * 13 + 9) as u8;
    }
    body
}

struct Fixture {
    host: Dispatch,
    client: ClientState,
}

impl Fixture {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let root = std::env::temp_dir().join(format!(
            "sr-snapshot-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        Self {
            host: Dispatch::new(root),
            client: ClientState::default(),
        }
    }

    fn publish(&self, name: &str, kind: u32, body: &[u8]) {
        publish_at(&self.host.root, name, kind, System.now_ns().unwrap(), body);
    }

    fn request(&mut self, command: u16, args: [u16; 3], body: &[u8]) -> Vec<u8> {
        call(&self.host, &mut self.client, PID, command, args, body)
    }

    fn register(&mut self) {
        assert_eq!(self.request(1, [0; 3], OFFER), expected(0, b"SRSNAP01"));
    }

    fn start(&mut self, kind: u16) -> u16 {
        let created = self.request(10, [kind, 0, 0], &[]);
        assert_eq!(created.len(), 10);
        assert_eq!(created[..6], expected(0, &[]));
        let id = u16::try_from(i32::from_le_bytes(created[6..].try_into().unwrap())).unwrap();
        for op in [11, 12] {
            assert_eq!(self.request(op, [id, 0, 0], &[]), expected(0, &[]));
        }
        id
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.host.root).unwrap();
    }
}

#[test]
fn exact_offer_and_ack_are_per_connection_and_require_successful_registration() {
    let mut f = Fixture::new();
    assert_eq!(f.request(1, [0; 3], OFFER), expected(-2, &[]));
    f.publish("eye.frame", 2, &eye(240));
    for legacy in [
        b"0.1.0-linux".as_slice(),
        b"0.1.0-linux;SRSNAP1\0",
        b"1.3.1.1",
    ] {
        assert_eq!(f.request(1, [0; 3], legacy), expected(0, &[]));
        assert_eq!(
            f.request(SNAPSHOT, [0, u16::MAX, 2], &[]),
            expected(-2, &[])
        );
    }
    f.register();
    let camera = f.start(11);
    let request = [camera, u16::MAX, 2];
    assert_eq!(f.request(SNAPSHOT, request, &[]), expected(0, &eye(240)));
    let mut other = ClientState::default();
    assert_eq!(
        call(&f.host, &mut other, PID, SNAPSHOT, request, &[]),
        expected(-2, &[])
    );
    assert_eq!(f.request(1, [0; 3], b"0.1.0-linux"), expected(0, &[]));
    assert_eq!(f.request(SNAPSHOT, request, &[]), expected(-2, &[]));
}

#[test]
fn adaptive_eye_layout_requires_negotiation_and_an_owned_running_camera() {
    let mut f = Fixture::new();
    f.publish("eye.frame", 2, &eye(440));
    assert_eq!(f.request(1, [0; 3], b"0.1.0-linux"), expected(0, &[]));
    let camera = f.start(11);
    let property = [camera, 0x5352, 0];
    assert_eq!(f.request(19, property, &[0]), expected(1, &[0]));
    f.register();
    for (size, status, value) in [(240, 13, 0), (440, 0, 0), (20464, 0, 1), (20584, 0, 1)] {
        f.publish("eye.frame", 2, &eye(size));
        assert_eq!(f.request(19, property, &[0]), expected(status, &[value]));
    }
    assert_eq!(f.request(13, [camera, 0, 0], &[]), expected(0, &[]));
    assert_eq!(f.request(19, property, &[0]), expected(-1, &[0]));
    assert_eq!(f.request(12, [camera, 0, 0], &[]), expected(0, &[]));
    assert_eq!(
        call(&f.host, &mut f.client, PID + 1, 19, property, &[0]),
        expected(-1, &[0])
    );
    fs::remove_file(f.host.root.join("eye.frame")).unwrap();
    assert_eq!(f.request(19, property, &[0]), expected(13, &[0]));
}

#[test]
fn all_snapshot_layouts_preserve_exact_sdk_and_optional_auxiliary_bytes() {
    let mut f = Fixture::new();
    f.publish("eye.frame", 2, &eye(20584));
    f.publish("lip.frame", 3, &lip(true));
    f.register();
    let eye_camera = f.start(11);
    let eye_predictor = f.start(14);
    let lip_camera = f.start(9);
    let lip_predictor = f.start(15);
    for pair in [
        [eye_camera, eye_predictor, 1],
        [lip_camera, lip_predictor, 1],
    ] {
        assert_eq!(f.request(16, pair, &[]), expected(0, &[]));
    }
    // Measurements alone are a camera-only SDK configuration. All layouts
    // carry the full SDK prefix; camera/prediction auxiliaries are optional.
    for (size, predictor) in [
        (240, eye_predictor),
        (440, u16::MAX),
        (20464, eye_predictor),
        (20584, eye_predictor),
    ] {
        let body = eye(size);
        f.publish("eye.frame", 2, &body);
        assert_eq!(
            f.request(SNAPSHOT, [eye_camera, predictor, 2], &[]),
            expected(0, &body)
        );
    }
    for preview in [false, true] {
        let body = lip(preview);
        f.publish("lip.frame", 3, &body);
        assert_eq!(
            f.request(SNAPSHOT, [lip_camera, lip_predictor, 3], &[]),
            expected(0, &body)
        );
    }
    assert_eq!(
        f.request(SNAPSHOT, [lip_camera, u16::MAX, 3], &[]),
        expected(1011, &[])
    );
    assert_eq!(
        f.request(SNAPSHOT, [eye_camera, eye_predictor, 4], &[]),
        expected(1, &[])
    );
    // V1 has a different SDK struct and must never be returned as a V2 body.
    fs::remove_file(f.host.root.join("lip.frame")).unwrap();
    f.publish("lip-v1.frame", 4, &[0; 116]);
    assert_eq!(
        f.request(SNAPSHOT, [lip_camera, lip_predictor, 3], &[]),
        expected(13, &[])
    );
}

#[test]
fn owner_state_and_link_checks_retire_old_handles_and_old_context_epochs() {
    let mut f = Fixture::new();
    f.publish("eye.frame", 2, &eye(20584));
    f.register();
    let camera = f.start(11);
    let predictor = f.start(14);
    let pair = [camera, predictor, 2];
    assert_eq!(f.request(SNAPSHOT, pair, &[]), expected(13, &[])); // Unlinked.
    assert_eq!(f.request(16, [camera, predictor, 1], &[]), expected(0, &[]));
    assert_eq!(
        f.request(SNAPSHOT, [predictor, camera, 2], &[]),
        expected(1011, &[])
    );
    // Another PID must start both modules even while our leases keep them running.
    let mut other = ClientState::default();
    let owner = PID + 1;
    assert_eq!(
        call(&f.host, &mut other, owner, 1, [0; 3], OFFER),
        expected(0, b"SRSNAP01")
    );
    assert_eq!(
        call(&f.host, &mut other, owner, SNAPSHOT, pair, &[]),
        expected(-1, &[])
    );
    assert_eq!(
        call(&f.host, &mut other, owner, 12, [camera, 0, 0], &[]),
        expected(0, &[])
    );
    assert_eq!(
        call(&f.host, &mut other, owner, SNAPSHOT, pair, &[]),
        expected(-1, &[])
    );
    assert_eq!(
        call(&f.host, &mut other, owner, 12, [predictor, 0, 0], &[]),
        expected(0, &[])
    );
    assert_eq!(
        call(&f.host, &mut other, owner, SNAPSHOT, pair, &[]),
        expected(0, &eye(20584))
    );
    assert_eq!(
        call(&f.host, &mut other, owner, 13, [camera, 0, 0], &[]),
        expected(0, &[])
    );
    assert_eq!(
        call(&f.host, &mut other, owner, SNAPSHOT, pair, &[]),
        expected(-1, &[])
    );
    assert_eq!(f.request(13, [camera, 0, 0], &[]), expected(0, &[]));
    assert_eq!(f.request(SNAPSHOT, pair, &[]), expected(-1, &[]));
    assert_eq!(f.request(12, [camera, 0, 0], &[]), expected(0, &[]));
    assert_eq!(f.request(15, [predictor, 0, 0], &[]), expected(0, &[]));
    let replacement = f.start(14);
    assert_ne!(replacement, predictor);
    assert_eq!(f.request(SNAPSHOT, pair, &[]), expected(1011, &[]));
    assert_eq!(
        f.request(SNAPSHOT, [camera, replacement, 2], &[]),
        expected(13, &[])
    );
    assert_eq!(f.request(2, [0; 3], &[]), expected(0, &[]));
    f.register();
    assert_eq!(f.start(11), camera);
    assert_eq!(f.start(14), predictor);
    assert_eq!(f.request(16, [camera, predictor, 1], &[]), expected(0, &[]));
    // Old peer and new handles share the same PID here, isolating the epoch gate.
    assert_eq!(
        call(&f.host, &mut other, PID, SNAPSHOT, pair, &[]),
        expected(-2, &[])
    );
}

#[test]
fn stale_future_or_invalid_frames_and_absent_producers_return_no_body() {
    let mut f = Fixture::new();
    let body = eye(440);
    f.publish("eye.frame", 2, &body);
    f.register();
    let camera = f.start(11);
    let args = [camera, u16::MAX, 2];
    for stamp in [0, u64::MAX] {
        publish_at(&f.host.root, "eye.frame", 2, stamp, &body);
        assert_eq!(f.request(SNAPSHOT, args, &[]), expected(13, &[]));
    }
    let mut malformed = body;
    malformed[240 + 24] ^= 123; // Wearable verbose echo no longer agrees with the SDK struct.
    f.publish("eye.frame", 2, &malformed);
    assert_eq!(f.request(SNAPSHOT, args, &[]), expected(13, &[]));
    fs::remove_file(f.host.root.join("eye.frame")).unwrap();
    assert_eq!(f.request(SNAPSHOT, args, &[]), expected(13, &[]));
}

#[test]
fn image_mode_validates_raw_measurements_and_legacy_weights_before_delivery() {
    let mut f = Fixture::new();
    f.publish("eye.frame", 2, &eye(20584));
    f.register();
    let camera = f.start(11);
    let request = [camera, u16::MAX, 2];
    for size in [20464, 20584] {
        let mut valid = eye(size);
        // Camera measurements can differ from the processed SDK measurements.
        valid[248..252].copy_from_slice(&3.75_f32.to_le_bytes());
        valid[240..248].fill(0xff); // unconstrained left-eye validity mask
        valid[385..388].fill(0xff); // padding after the convergence boolean
        valid[440..444].copy_from_slice(&(-1.0_f32).to_le_bytes());
        f.publish("eye.frame", 2, &valid);
        assert_eq!(f.request(SNAPSHOT, request, &[]), expected(0, &valid));
        for (offset, word) in [
            (248, f32::NAN.to_le_bytes()),          // camera left eye
            (296, f32::INFINITY.to_le_bytes()),     // camera right eye
            (344, f32::NEG_INFINITY.to_le_bytes()), // camera combined eye
            (384, [2, 0xff, 0xff, 0xff]),           // convergence flag plus padding
            (388, f32::NAN.to_le_bytes()),          // convergence distance
            (392, (-1i32).to_le_bytes()),           // improvement count
            (392, 11_i32.to_le_bytes()),
            (440, f32::NAN.to_le_bytes()),      // first legacy output
            (460, f32::INFINITY.to_le_bytes()), // last legacy output
        ] {
            let mut bad = valid.clone();
            bad[offset..offset + 4].copy_from_slice(&word);
            f.publish("eye.frame", 2, &bad);
            assert_eq!(
                f.request(SNAPSHOT, request, &[]).as_slice(),
                expected(13, &[]),
                "layout {size}, offset {offset}"
            );
        }
    }
}
