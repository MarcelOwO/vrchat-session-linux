use super::*;
use crate::eye_stream::gaze::DEFAULT_SENSITIVITY;
use std::os::fd::AsRawFd;

fn camera_frame(f: &Fixture, images: bool) -> fs::File {
    if images {
        f.eye(1);
    } else {
        f.publish("eye.frame", 2, &[0; 440]);
    }
    let file = fs::File::open(f.host.root.join("eye.frame")).unwrap();
    assert_eq!(
        unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) },
        0
    );
    crate::eye_modules::mark_camera(&file, &[9; 16]).unwrap();
    if images {
        crate::eye_modules::mark(&file, &[9; 16]).unwrap();
    }
    file
}

impl Producer {
    fn next(&self) -> EyeParameter {
        self.requests.recv_timeout(Duration::from_secs(2)).unwrap()
    }
    fn camera_state(&self, phase: Option<ModuleState>) -> u64 {
        let EyeParameter::HostedCamera(state) = self.next() else {
            panic!("expected camera state")
        };
        assert_eq!(
            (state.state, state.camera_running, state.linked),
            (phase, false, false)
        );
        assert_ne!(state.generation, 0);
        state.generation
    }
    fn restored(&self, expected: f64, active: bool) {
        let EyeParameter::RestoreHostedCamera { value, explicit } = self.next() else {
            panic!("expected camera restore")
        };
        assert_eq!((value.to_bits(), explicit), (expected.to_bits(), active));
    }
}

fn get(f: &mut Fixture, id: i16) -> (i32, u64) {
    let (status, bytes) = f.request(19, [id, 2, 3], 0, &[0; 8]);
    (status, u64::from_le_bytes(bytes.try_into().unwrap()))
}

fn set(f: &mut Fixture, id: i16, value: f64) -> i32 {
    f.request(20, [id, 2, 3], 0, &value.to_le_bytes()).0
}

#[test]
fn camera_settings_remain_private_and_only_new_generations_restore_the_default_mode() {
    use ModuleState::*;
    for images in [false, true] {
        let mut f = Fixture::new();
        let _frame = camera_frame(&f, images);
        let producer = Producer::new(&f.host.root);
        assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
        let id = f.start(11);
        let initial = producer.camera_state(Some(Created));
        producer.restored(DEFAULT_SENSITIVITY, false);
        assert_eq!(producer.camera_state(Some(Initialized)), initial);
        assert_eq!(producer.camera_state(Some(Running)), initial);
        // Continuous bytes cannot stand in for a camera publication from this generation.
        assert_eq!(f.request(17, [id, 1, 0], 0, &fields(&[3])).0, NO_DATA);
        assert_eq!(set(&mut f, id, 0.4), 0);
        assert_eq!(set(&mut f, id, 0.4), 0); // real SDK sets always reach the filter
        for _ in 0..2 {
            assert_eq!(producer.next(), EyeParameter::HostedCameraSet(0.4));
        }
        assert_eq!(get(&mut f, id), (0, 0.4f64.to_bits()));
        assert_eq!(producer.next(), EyeParameter::HostedCameraGet);
        assert_eq!(
            crate::eye_parameters::exchange(&f.host.root, EyeParameter::Get),
            Ok(DEFAULT_SENSITIVITY)
        );
        assert_eq!(producer.next(), EyeParameter::Get);
        for (cmd, phase) in [
            (13, Stopped),
            (14, Released),
            (11, Initialized),
            (12, Running),
        ] {
            assert_eq!(f.request(cmd, [id, 0, 0], 0, &[]).0, 0);
            assert_eq!(producer.camera_state(Some(phase)), initial);
        }
        assert_eq!(f.request(2, [0; 3], 0, &[]).0, 0);
        assert_eq!(producer.camera_state(None), initial);
        assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
        let next = f.start(11);
        let created = producer.camera_state(Some(Created));
        assert_ne!(created, initial);
        producer.restored(0.4, false);
        assert_eq!(producer.camera_state(Some(Initialized)), created);
        assert_eq!(producer.camera_state(Some(Running)), created);
        assert_eq!(get(&mut f, next), (0, 0.4f64.to_bits()));
        assert_eq!(producer.next(), EyeParameter::HostedCameraGet);
    }
}

#[test]
fn acknowledged_and_detached_camera_settings_reach_the_right_replacement() {
    use ModuleState::*;
    let mut f = Fixture::new();
    let file = camera_frame(&f, false);
    let producer = Producer::new(&f.host.root);
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    let id = f.start(11);
    let generation = producer.camera_state(Some(Created));
    producer.restored(DEFAULT_SENSITIVITY, false);
    producer.camera_state(Some(Initialized));
    producer.camera_state(Some(Running));
    assert_eq!(set(&mut f, id, 0.2), 0);
    assert_eq!(producer.next(), EyeParameter::HostedCameraSet(0.2));
    let before = f.host.hosted_read(11).unwrap();
    drop(producer);
    let replacement = Producer::new(&f.host.root);
    f.host.refresh_predictors();
    assert_eq!(replacement.camera_state(Some(Running)), generation);
    replacement.restored(0.2, true);
    assert!(f.host.hosted_read(11).unwrap().initialized_ns > before.initialized_ns);
    drop(file);
    drop(replacement);
    assert_eq!(get(&mut f, id), (0, 0.2f64.to_bits()));
    let nan = f64::from_bits(0x7ff8_0000_0000_3456);
    assert_eq!(set(&mut f, id, nan), 0);
    assert_eq!(set(&mut f, id, 1.4), 1);
    assert_eq!(get(&mut f, id), (0, nan.to_bits()));
    let _frame = camera_frame(&f, false);
    let third = Producer::new(&f.host.root);
    f.host.refresh_predictors();
    assert_eq!(third.camera_state(Some(Running)), generation);
    let EyeParameter::HostedCameraSet(value) = third.next() else {
        panic!("detached Set was not applied")
    };
    assert_eq!(value.to_bits(), nan.to_bits());
    assert_eq!(get(&mut f, id), (0, nan.to_bits()));
    assert_eq!(third.next(), EyeParameter::HostedCameraGet);
}

#[test]
fn a_new_camera_callback_after_resume_waits_for_the_next_frame_while_polling_retains_the_last() {
    use crate::{
        eye_modules::{self, CameraRecord},
        eye_processing::IMAGE_PAYLOAD_BYTES,
        sdk_host::SdkHost,
    };
    use std::{
        io::{Read, Write},
        net::TcpStream,
    };
    let f = Fixture::new();
    let _frame = camera_frame(&f, true);
    let _producer = Producer::new(&f.host.root);
    let service = SdkHost::start(&f.host.root, 0, 0).unwrap();
    let host = &service.callbacks.dispatch;
    let mut client = ClientState::default();
    let mut call = |cmd, args, body: &[u8]| send(host, &mut client, 33, cmd, args, 0, body);
    assert_eq!(call(1, [0; 3], &[]).0, 0);
    let (status, handle) = call(10, [11, 0, 0], &[]);
    assert_eq!(status, 0);
    let id = i32::from_le_bytes(handle.try_into().unwrap()) as i16;
    for cmd in [11, 12] {
        assert_eq!(call(cmd, [id, 0, 0], &[]).0, 0);
    }
    // A successful SDK command updates the registry immediately. The producer
    // may still be acknowledging its lifecycle on the host's control thread.
    let ready_generation = || {
        assert!(
            host.camera.prepare(&host.root, Node::Camera),
            "producer did not acknowledge the pending camera state"
        );
        host.hosted_read(11).unwrap().generation
    };
    let generation = ready_generation();
    let publish = |seq: i32| {
        let mut bytes = vec![0; IMAGE_PAYLOAD_BYTES];
        bytes[4..8].copy_from_slice(&seq.to_le_bytes());
        let mut payload = Vec::new();
        eye_modules::encode([9; 16], &bytes, &[None, None], &mut payload).unwrap();
        // Just as on the producer, make both camera data and its generation
        // visible in the same rename.
        f.publish("camera.tmp", eye_modules::KIND, &payload);
        let tmp = f.host.root.join("camera.tmp");
        CameraRecord {
            generation,
            revision: seq as u64,
            time: System.now_ns().unwrap(),
        }
        .write(&fs::File::open(&tmp).unwrap())
        .unwrap();
        fs::rename(tmp, f.host.root.join("eye-modules.frame")).unwrap();
    };
    publish(42);
    assert_eq!(call(17, [id, 1, 0], &fields(&[1])).0, 0);
    for cmd in [13, 12] {
        assert_eq!(call(cmd, [id, 0, 0], &[]).0, 0);
    }
    assert_eq!(ready_generation(), generation);
    let (status, old) = call(17, [id, 1, 0], &fields(&[1]));
    assert_eq!(status, 0);
    assert_eq!(&old[24..], &42_i32.to_le_bytes());

    let mut sub = TcpStream::connect(("127.0.0.1", service.callbacks.for_module(11))).unwrap();
    sub.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
    sub.write_all(b"\0SP\0\0!\0\0").unwrap();
    let mut header = [0; 8];
    sub.read_exact(&mut header).unwrap();
    assert_eq!(&header, b"\0SP\0\0 \0\0");
    sub.set_read_timeout(Some(Duration::from_millis(80)))
        .unwrap();
    let no_event = sub.read(&mut header).unwrap_err();
    assert!(matches!(
        no_event.kind(),
        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
    ));
    publish(43);
    sub.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
    sub.read_exact(&mut header).unwrap();
    let length = u64::from_be_bytes(header);
    assert_eq!(length, 20208);
    let mut payload = vec![0; length as usize];
    sub.read_exact(&mut payload).unwrap();
    assert_eq!(&payload[20000..20004], &43_i32.to_le_bytes());
}
