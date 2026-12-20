use super::*;
use crate::eye_parameters::Request as EyeParameter;
use std::{
    fs,
    os::unix::fs::DirBuilderExt,
    sync::atomic::{AtomicUsize, Ordering},
};

struct Fixture {
    host: Dispatch,
    client: ClientState,
}
impl Fixture {
    fn new() -> Self {
        static ID: AtomicUsize = AtomicUsize::new(0);
        let root = std::env::temp_dir().join(format!(
            "srl-sdk-dispatch-{}-{}",
            std::process::id(),
            ID.fetch_add(1, Ordering::Relaxed)
        ));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        Self {
            host: Dispatch::new(root),
            client: ClientState::default(),
        }
    }

    fn publish(&self, file: &str, kind: u32, data: &[u8]) {
        let mut publication = b"SRLINUX1".to_vec();
        publication.extend(kind.to_le_bytes());
        publication.extend((data.len() as u32).to_le_bytes());
        publication.extend(System.now_ns().unwrap().to_le_bytes());
        publication.extend(data);
        fs::write(self.host.root.join(file), publication).unwrap();
    }

    fn eye(&self, seq: i32) {
        let mut eye = vec![0; crate::eye_processing::IMAGE_PAYLOAD_BYTES];
        eye[4..8].copy_from_slice(&seq.to_le_bytes());
        eye[8..12].copy_from_slice(&(seq * 7).to_le_bytes());
        let prediction = sranipal_core::eye_sdk::FRAME_BYTES + 200;
        eye[prediction..prediction + 4].copy_from_slice(&(seq as f32).to_le_bytes());
        self.publish("eye.frame", 2, &eye);
    }

    fn request(&mut self, command: u16, args: [i16; 3], seq: u16, body: &[u8]) -> (i32, Vec<u8>) {
        send(&self.host, &mut self.client, 5, command, args, seq, body)
    }

    fn start(&mut self, kind: i16) -> i16 {
        let (code, id) = self.request(10, [kind, 0, 0], 1, &[]);
        assert_eq!(code, 0);
        let id = i16::try_from(i32::from_le_bytes(id.try_into().unwrap())).unwrap();
        for cmd in [11, 12] {
            assert_eq!(self.request(cmd, [id, 0, 0], 2, &[]).0, 0);
        }
        id
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.host.root).unwrap();
    }
}

fn send(
    host: &Dispatch,
    client: &mut ClientState,
    pid: u32,
    command: u16,
    args: [i16; 3],
    seq: u16,
    body: &[u8],
) -> (i32, Vec<u8>) {
    let mut packet = pid.to_le_bytes().to_vec();
    packet.extend(seq.to_le_bytes());
    packet.extend(command.to_le_bytes());
    for arg in args {
        packet.extend(arg.to_le_bytes());
    }
    packet.extend(body);
    let reply = host
        .request(client, &packet, |kind| 9000 + kind as u16)
        .unwrap();
    assert_eq!(&reply[..2], &seq.to_le_bytes());
    (
        i32::from_le_bytes(reply[2..6].try_into().unwrap()),
        reply[6..].to_vec(),
    )
}
fn fields(ids: &[u16]) -> Vec<u8> {
    let mut descriptors = vec![0xab; 24 * ids.len()];
    for (entry, id) in descriptors.as_chunks_mut::<24>().0.iter_mut().zip(ids) {
        entry[2..4].copy_from_slice(&id.to_le_bytes());
    }
    descriptors
}

#[test]
fn desktop_eye_stop_pauses_legacy_callbacks_and_keeps_their_handles() {
    let mut f = Fixture::new();
    f.eye(1);
    f.publish("lip.frame", 3, &[0; 248]);
    assert_eq!(f.request(1, [0; 3], 1, b"1.3").0, 0);
    let subscriptions = [11, 12, 14, 15].map(|kind| {
        f.start(kind);
        let token = f.host.callback_token(kind.into()).unwrap();
        let before = f.host.callback_state(kind.into(), token);
        assert!(before.alive && before.running);
        (i32::from(kind), token, before.generation)
    });
    f.host.stop_legacy_eye_modules();
    for (kind, token, generation) in subscriptions {
        let state = f.host.callback_state(kind, token);
        assert!(state.alive);
        assert_eq!(state.running, matches!(kind, 14 | 15));
        assert_eq!(state.generation != generation, matches!(kind, 11 | 12));
        f.host.stop_legacy_eye_modules();
        assert_eq!(
            f.host.callback_state(kind, token).generation,
            state.generation
        );
    }
}

#[test]
fn availability_ownership_and_callback_retirement_follow_source_and_registry() {
    let mut f = Fixture::new();
    assert_eq!(f.request(1, [0; 3], 1, b"1.3").0, -2);
    assert_eq!(
        f.request(10, [15, 0, 0], 2, &[]),
        (-2, INVALID_HANDLE.to_le_bytes().to_vec())
    );
    f.publish("lip.frame", 3, &[0; 248]);
    assert_eq!(f.request(1, [0; 3], 3, b"1.3").0, 0);
    assert_eq!(f.request(10, [13, 0, 0], 4, &[]).0, -1);
    assert_eq!(f.request(10, [29, 0, 0], 4, &[]).0, 1);
    assert_eq!(f.request(10, [11, 0, 0], 4, &[]).0, DEVICE_UNAVAILABLE);
    let id = f.start(15);
    let token = f.host.callback_token(15).unwrap();
    let first = f.host.callback_state(15, token);
    assert!(first.alive && first.running);
    let mut other = ClientState::default();
    assert_eq!(send(&f.host, &mut other, 20, 12, [id, 0, 0], 10, &[]).0, 0);
    assert_eq!(f.request(13, [id, 0, 0], 11, &[]).0, 0);
    assert!(f.host.callback_state(15, token).running);
    let (status, info) = f.request(21, [id, 0, 0], 12, &[0; 20]);
    assert_eq!(status, 0);
    assert_eq!(info[4], 2);
    assert_eq!(&info[12..14], &9015u16.to_le_bytes());
    fs::remove_file(f.host.root.join("lip.frame")).unwrap();
    assert_eq!(f.request(21, [id, 0, 0], 12, &[0; 20]).1[4], 0);
    assert!(!f.host.callback_state(15, token).running);
    assert_eq!(f.request(18, [id, 1, 0], 13, &fields(&[0])).0, 0);
    assert_eq!(
        f.request(17, [id, 1, 0], 14, &fields(&[0])),
        (NO_DATA, vec![])
    );
    f.publish("lip.frame", 3, &[0; 248]);
    let resumed = f.host.callback_state(15, token);
    assert!(resumed.running && resumed.generation > first.generation);
    assert_eq!(f.request(2, [0; 3], 15, &[]).0, 0);
    assert_eq!(f.request(1, [0; 3], 16, &[]).0, 0);
    assert_eq!(f.start(15), id);
    assert!(!f.host.callback_state(15, token).alive);
}

#[test]
fn connected_camera_initializes_before_first_sample_and_retires_across_reacquisition() {
    use crate::{eye_processing, publication::EyePublisher};
    let mut f = Fixture::new();
    let mut idle = EyePublisher::new(&f.host.root).unwrap();
    // Discovery holds the output reservation, but no tracker is streaming yet.
    assert_eq!(f.request(1, [0; 3], 1, b"1.3").0, -2);
    idle.announce_streaming(false).unwrap();
    assert_eq!(f.request(1, [0; 3], 2, b"1.3").0, 0);
    let camera = f.start(11);
    assert_eq!(f.request(19, [camera, 14, 0], 3, &[0]), (0, vec![1]));
    assert_eq!(f.request(10, [14, 0, 0], 4, &[]).0, 1018);
    assert_eq!(
        f.request(17, [camera, 1, 0], 5, &fields(&[3])),
        (NO_DATA, vec![])
    );
    assert!(!f.host.root.join("eye.frame").exists());

    // Gaze loss can produce an invalid sample; detection still means connected.
    let sample = eye_processing::wearable(&[0; 200], 3, 5).unwrap();
    idle.publish(&sample, System.now_ns().unwrap()).unwrap();
    assert_eq!(f.request(19, [camera, 14, 0], 6, &[0]), (0, vec![1]));
    idle.close().unwrap();
    assert_eq!(f.request(19, [camera, 14, 0], 7, &[0]), (0, vec![0]));
    assert!(f.host.root.join("eye-camera.ready").exists());

    let mut next = EyePublisher::new(&f.host.root).unwrap();
    next.announce_streaming(true).unwrap();
    assert_eq!(f.request(19, [camera, 14, 0], 8, &[0]), (0, vec![1]));
    f.start(14);
    assert_eq!(
        f.request(17, [camera, 1, 0], 9, &fields(&[3])),
        (NO_DATA, vec![])
    );
    next.close().unwrap();
    assert_eq!(f.request(19, [camera, 14, 0], 10, &[0]), (0, vec![0]));
}

#[test]
fn split_eye_reads_pin_one_publication_per_client_and_reject_changed_links() {
    let mut f = Fixture::new();
    f.eye(14);
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    let camera = f.start(11);
    let predictor = f.start(12);
    assert_eq!(f.request(16, [camera, predictor, 1], 0, &[]).0, 0);
    assert_eq!(f.request(17, [camera, 1, 0], u16::MAX, &fields(&[3])).0, 0);
    f.eye(15);
    let (_, other) = send(
        &f.host,
        &mut ClientState::default(),
        21,
        17,
        [camera, 2, 0],
        0,
        &fields(&[1, 2]),
    );
    assert_eq!(&other[48..52], &15i32.to_le_bytes());
    let (code, old) = f.request(17, [predictor, 3, 0], 0, &fields(&[2, 3, 0]));
    assert_eq!(code, 0);
    assert_eq!(&old[72..76], &14i32.to_le_bytes());
    assert_eq!(&old[76..80], &(14i32 * 7).to_le_bytes());
    assert_eq!(&old[80..84], &14f32.to_le_bytes());
    assert_eq!(f.request(17, [camera, 1, 0], 8, &fields(&[3])).0, 0);
    assert_eq!(f.request(16, [camera, predictor, -1], 3, &[]).0, 0);
    assert_eq!(
        f.request(17, [predictor, 3, 0], 9, &fields(&[2, 3, 0])),
        (NO_DATA, vec![])
    );
    assert_eq!(
        f.request(17, [predictor, 3, 0], 10, &fields(&[2, 3, 0])).0,
        0
    );
}

#[test]
fn file_only_controls_and_wearable_modules_report_actual_capabilities() {
    let mut f = Fixture::new();
    f.publish("eye.frame", 2, &[0; 440]);
    assert_eq!(f.request(1, [0; 3], 1, &[]).0, 0);
    assert_eq!(f.request(10, [14, 0, 0], 2, &[]).0, 1018);
    let camera = f.start(11);
    assert_eq!(f.request(19, [camera, 14, 0], 0, &[0]), (0, vec![1]));
    assert_eq!(
        f.request(19, [camera, 13, 0], 0, &[0]),
        (DEVICE_UNAVAILABLE, vec![0])
    );
    assert_eq!(
        f.request(19, [camera, 4, 4], 0, &[0; 8]),
        (1025, vec![0; 8])
    );
    assert_eq!(
        f.request(19, [camera, 2, 3], 0, &[0; 8]),
        (NO_DATA, vec![0; 8])
    );
    assert_eq!(
        f.request(20, [camera, 2, 3], 0, &1.5f64.to_le_bytes()).0,
        NO_DATA
    );
    assert_eq!(f.request(20, [camera, 15, 0], 0, &[2]).0, 1);
    assert_eq!(
        f.request(20, [camera, 15, 0], 0, &[1]).0,
        DEVICE_UNAVAILABLE
    );
    let (code, clock) = f.request(19, [camera, 16, 4], 2, &[0; 8]);
    assert_eq!(code, 0);
    assert!(clock
        .as_chunks::<4>()
        .0
        .iter()
        .all(|word| u32::from_le_bytes(*word) < 1 << 20));
    fs::remove_file(f.host.root.join("eye.frame")).unwrap();
    assert_eq!(f.request(19, [camera, 14, 0], 0, &[0]), (0, vec![0]));
    assert_eq!(
        f.request(19, [camera, 16, 4], 2, &[0; 8]),
        (DEVICE_UNAVAILABLE, vec![0; 8])
    );
    f.publish("eye.frame", 2, &[0; 240]);
    assert_eq!(f.request(10, [14, 0, 0], 2, &[]).0, 0);
}

#[test]
fn facial_polling_continues_during_an_eye_producer_control_exchange() {
    use crate::eye_parameters::Server;
    use std::time::{Duration, Instant};

    let mut f = Fixture::new();
    f.eye(12);
    f.publish("lip.frame", 3, &[0; 248]);
    assert_eq!(f.request(1, [0; 3], 1, &[]).0, 0);
    let camera = f.start(11);
    let predictor = f.start(12);
    let facial = f.start(15);
    let mut server = Server::bind(&f.host.root).unwrap();
    let host = &f.host;
    for (handle, command, parameter, form, operation, value) in [
        (camera, 19, 2, 3, EyeParameter::Get, 0.375_f64),
        (camera, 20, 2, 3, EyeParameter::Set(0.375), 0.375),
        (camera, 19, 13, 0, EyeParameter::CalibrationNeeded, 1.0),
        (
            predictor,
            20,
            0,
            0,
            EyeParameter::Predictor(
                sranipal_core::eye::Version::V1,
                PredictorCommand::SetBypass(true),
            ),
            1.0,
        ),
    ] {
        std::thread::scope(|threads| {
            let body = if form == 0 {
                vec![u8::from(command == 20)]
            } else {
                value.to_le_bytes().to_vec()
            };
            let peer = threads.spawn(move || {
                send(
                    host,
                    &mut ClientState::default(),
                    7,
                    command,
                    [handle, parameter, form],
                    5,
                    &body,
                )
            });
            let mut handled = false;
            let deadline = Instant::now() + Duration::from_secs(2);
            while !handled && Instant::now() < deadline {
                server
                    .service(|request| {
                        assert_eq!(request, operation);
                        // Poll another camera before acknowledging this eye operation.
                        f.publish("lip.frame", 3, &[0; 248]);
                        let reply = send(
                            host,
                            &mut ClientState::default(),
                            11,
                            17,
                            [facial, 1, 0],
                            8,
                            &fields(&[0]),
                        );
                        assert_eq!(reply.0, 0);
                        assert_eq!(&reply.1[8..16], &240_u64.to_le_bytes());
                        assert_eq!(&reply.1[24..], &[0; 240]);
                        handled = true;
                        Ok(value)
                    })
                    .unwrap();
                std::thread::yield_now();
            }
            assert!(handled, "producer received no eye control request");
            let expected = match operation {
                EyeParameter::Get => value.to_le_bytes().to_vec(),
                EyeParameter::Set(_) | EyeParameter::Predictor(..) | EyeParameter::Hosted(..) => {
                    Vec::new()
                }
                EyeParameter::CalibrationNeeded => vec![1],
                _ => unreachable!(),
            };
            assert_eq!(peer.join().unwrap(), (0, expected));
        });
    }
}

#[test]
fn existing_predictor_pauses_on_wearable_only_frames_and_recovers_on_images() {
    let mut f = Fixture::new();
    f.eye(20);
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    let predictor = f.start(14);
    let token = f.host.callback_token(14).unwrap();
    assert!(f.host.callback_state(14, token).running);
    f.publish("eye.frame", 2, &[0; 440]);
    assert!(!f.host.callback_state(14, token).running);
    assert_eq!(f.request(21, [predictor, 0, 0], 0, &[0; 20]).1[4], 0);
    assert_eq!(
        f.request(17, [predictor, 1, 0], 0, &fields(&[2])).0,
        NO_DATA
    );
    assert_eq!(f.request(13, [predictor, 0, 0], 0, &[]).0, 0);
    assert_eq!(f.request(12, [predictor, 0, 0], 0, &[]).0, -2);
    f.eye(21);
    assert_eq!(f.request(12, [predictor, 0, 0], 0, &[]).0, 0);
    assert!(f.host.callback_state(14, token).running);
}

#[test]
fn invalid_request_does_not_change_client_ownership_or_context() {
    let mut f = Fixture::new();
    for bad in [vec![0; 5], vec![0; 14], {
        let mut p = vec![0; 14];
        p[6] = 10;
        p.push(0);
        p
    }] {
        assert_eq!(
            f.host
                .request(&mut f.client, &bad, |_| 0)
                .unwrap_err()
                .kind(),
            io::ErrorKind::InvalidData
        );
    }
    assert!(!f.host.lock().registry.active());
}
mod predictors;
