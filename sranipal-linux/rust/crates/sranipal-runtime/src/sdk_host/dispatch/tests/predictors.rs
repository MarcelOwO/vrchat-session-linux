use super::*;
use crate::eye_parameters::{PredictorCommand::*, Server};
use sranipal_core::eye::Version::{V1, V2};
use std::{
    sync::{
        atomic::{AtomicBool, AtomicI32},
        mpsc::{self, Receiver},
        Arc,
    },
    thread,
    time::Duration,
};

struct Producer {
    stop: Arc<AtomicBool>,
    fail_next: Arc<AtomicI32>,
    worker: Option<thread::JoinHandle<()>>,
    requests: Receiver<EyeParameter>,
}

impl Producer {
    fn new(root: &std::path::Path) -> Self {
        Self::on(Server::bind(root).unwrap())
    }

    fn on(mut server: Server) -> Self {
        let (sender, requests) = mpsc::channel();
        let stop = Arc::new(AtomicBool::new(false));
        let done = stop.clone();
        let fail_next = Arc::new(AtomicI32::new(0));
        let fail = fail_next.clone();
        let worker = thread::spawn(move || {
            let mut camera_factor = crate::eye_stream::gaze::DEFAULT_SENSITIVITY;
            let mut camera_explicit = false;
            let mut generation = None;
            let mut continuous = camera_factor;
            while !done.load(Ordering::Acquire) {
                server
                    .service(|request| {
                        sender.send(request).unwrap();
                        let error = fail.swap(0, Ordering::AcqRel);
                        if error != 0 {
                            return Err(error);
                        }
                        match request {
                            EyeParameter::Predictor(_, SetBypass(bypass)) => Ok(f64::from(bypass)),
                            EyeParameter::Predictor(_, Reset | Reinitialize) => Ok(0.0),
                            EyeParameter::Hosted(_, state) => Ok(state.acknowledgement()),
                            EyeParameter::HostedCamera(state) => {
                                if generation != Some(state.generation) || state.state.is_none() {
                                    camera_explicit = false;
                                }
                                generation = state.state.map(|_| state.generation);
                                Ok(state.acknowledgement())
                            }
                            EyeParameter::HostedCameraSet(value) => {
                                camera_factor = value;
                                camera_explicit = true;
                                Ok(value)
                            }
                            EyeParameter::HostedCameraGet => Ok(camera_factor),
                            EyeParameter::RestoreHostedCamera { value, explicit } => {
                                let changed = camera_factor.to_bits() != value.to_bits()
                                    || camera_explicit != explicit;
                                camera_factor = value;
                                camera_explicit = explicit;
                                Ok(f64::from(changed))
                            }
                            EyeParameter::Get => Ok(continuous),
                            EyeParameter::Set(value) => {
                                continuous = value;
                                Ok(value)
                            }
                            _ => panic!("unexpected operation {request:?}"),
                        }
                    })
                    .unwrap();
                thread::park_timeout(Duration::from_millis(1));
            }
        });
        Self {
            stop,
            fail_next,
            worker: Some(worker),
            requests,
        }
    }

    fn expect(&self, version: sranipal_core::eye::Version, command: PredictorCommand) {
        assert_eq!(
            self.requests.recv_timeout(Duration::from_secs(2)).unwrap(),
            EyeParameter::Predictor(version, command)
        );
    }
}

impl Drop for Producer {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        let worker = self.worker.take().unwrap();
        worker.thread().unpark();
        worker.join().unwrap();
    }
}

#[test]
fn only_a_controllable_stereo_producer_acknowledges_a_valid_set() {
    let mut f = Fixture::new();
    assert_eq!(f.request(20, [0; 3], 0, &[1]).0, -2);
    f.eye(10);
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    assert_eq!(f.request(20, [0; 3], 0, &[1]).0, 1011);
    let predictor = f.start(12);
    let args = [predictor, 0, 0];
    assert_eq!(f.request(20, args, 0, &[2]).0, 1);
    assert_eq!(f.request(20, args, 0, &[0]).0, DEVICE_UNAVAILABLE);
    let producer = Producer::new(&f.host.root);
    f.publish("eye.frame", 2, &[0; 240]);
    assert_eq!(f.request(20, args, 0, &[0]).0, DEVICE_UNAVAILABLE);
    f.eye(11);
    assert_eq!(f.request(20, args, 0, &[0]).0, 0);
    producer.expect(V1, SetBypass(false));
    producer.fail_next.store(NO_DATA, Ordering::Release);
    assert_eq!(f.request(20, args, 0, &[1]).0, NO_DATA);
    producer.expect(V1, SetBypass(true));
    f.host.refresh_predictors();
    producer.expect(V1, SetBypass(false)); // unsuccessful setter cannot become durable
    f.publish("eye.frame", 2, &[0; 440]);
    assert_eq!(f.request(20, args, 0, &[1]).0, NO_DATA);
    assert!(producer.requests.try_recv().is_err());
    fs::remove_file(f.host.root.join("eye.frame")).unwrap();
    assert_eq!(f.request(20, args, 0, &[1]).0, DEVICE_UNAVAILABLE);
    f.publish("eye.frame", 2, &[0; 440]);
    drop(producer);
    assert_eq!(f.request(20, args, 0, &[1]).0, DEVICE_UNAVAILABLE);
    f.eye(11);
    // A dead producer can leave its Unix socket inode in the frame directory.
    drop(
        std::os::unix::net::UnixListener::bind(f.host.root.join(crate::eye_parameters::NAME))
            .unwrap(),
    );
    assert_eq!(f.request(20, args, 0, &[1]).0, DEVICE_UNAVAILABLE);
}

#[test]
fn selections_are_global_per_module_and_only_real_destruction_retires_them() {
    let mut f = Fixture::new();
    f.eye(10);
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    let old = f.start(12);
    let new = f.start(14);
    let producer = Producer::new(&f.host.root);
    for (id, version) in [(old, V1), (new, V2)] {
        assert_eq!(f.request(20, [id, 0, 0], 0, &[1]).0, 0);
        producer.expect(version, SetBypass(true));
    }
    // A second connection can start the same module; releasing one owner leaves it running.
    assert_eq!(
        send(
            &f.host,
            &mut ClientState::default(),
            11,
            12,
            [old, 0, 0],
            0,
            &[]
        )
        .0,
        0
    );
    assert_eq!(f.request(13, [old, 0, 0], 0, &[]).0, 0);
    assert_eq!(f.request(14, [old, 0, 0], 0, &[]).0, 1021);
    assert_eq!(
        send(
            &f.host,
            &mut ClientState::default(),
            11,
            13,
            [old, 0, 0],
            0,
            &[]
        )
        .0,
        0
    );
    assert_eq!(f.request(14, [old, 0, 0], 0, &[]).0, 0);
    // Reinitialize returns to the selected bypass and resets only this branch's history.
    assert_eq!(f.request(11, [old, 0, 0], 0, &[]).0, 0);
    producer.expect(V1, Reinitialize);
    assert_eq!(f.request(11, [old, 0, 0], 0, &[]).0, 0);
    assert_eq!(f.request(12, [old, 0, 0], 0, &[]).0, 0);
    assert_eq!(f.request(15, [old, 0, 0], 0, &[]).0, 0);
    producer.expect(V1, Reset);
    assert_eq!(f.request(20, [old, 0, 0], 0, &[1]).0, 1011);
    let replacement = f.start(12);
    assert_ne!(old, replacement);
    assert_eq!(f.request(2, [0; 3], 0, &[]).0, 0);
    producer.expect(V2, Reset);
    assert!(producer.requests.try_recv().is_err());
}

#[test]
fn a_running_host_restores_acknowledged_settings_to_a_replacement_producer() {
    let mut f = Fixture::new();
    f.eye(10);
    let mut service = crate::sdk_host::SdkHost::start(&f.host.root, 0, 0).unwrap();
    let host = &service.callbacks.dispatch;
    let mut call = |command, handle, body: &[u8]| {
        send(host, &mut f.client, 11, command, [handle, 0, 0], 0, body)
    };
    assert_eq!(call(1, 0, &[]).0, 0);
    let mut handles = vec![];
    for kind in [12, 14] {
        let (status, bytes) = call(10, kind, &[]);
        assert_eq!(status, 0);
        handles.push(i32::from_le_bytes(bytes.try_into().unwrap()) as i16);
    }
    let producer = Producer::new(&host.root);
    for &id in &handles {
        assert_eq!(call(20, id, &[1]).0, 0);
    }
    producer.expect(V1, SetBypass(true));
    producer.expect(V2, SetBypass(true));
    drop(producer);
    assert_eq!(call(15, handles[0], &[]).0, 0);
    let replacement = Producer::new(&host.root);
    // The old client's master connection is idle. The host must reapply on its own.
    replacement.expect(V1, Reset);
    replacement.expect(V2, SetBypass(true));
    assert_eq!(call(2, 0, &[]).0, 0);
    replacement.expect(V2, Reset);
    service.shutdown().unwrap();
    assert!(replacement.requests.try_recv().is_err());
}

#[test]
fn sdk_reads_hold_only_future_predictions_with_the_wrong_selected_mode() {
    let mut f = Fixture::new();
    f.eye(100);
    assert_eq!(f.request(1, [0; 3], 0, snapshot::OFFER).0, 0);
    let camera = f.start(11);
    let legacy = f.start(12);
    let v2 = f.start(14);
    assert_eq!(f.request(16, [camera, v2, 1], 0, &[]).0, 0);
    let producer = Producer::new(&f.host.root);
    assert_eq!(f.request(20, [v2, 0, 0], 0, &[1]).0, 0);
    producer.expect(V2, SetBypass(true));
    let snap = [camera, v2, 2];
    // The last pre-set, already-acquired frame is still valid until the next sample.
    assert_eq!(f.request(17, [v2, 1, 0], 0, &fields(&[0])).0, 0);
    assert_eq!(f.request(snapshot::COMMAND, snap, 1, &[]).0, 0);

    f.eye(101);
    assert_eq!(f.request(17, [v2, 1, 0], 0, &fields(&[0])).0, NO_DATA);
    assert_eq!(f.request(snapshot::COMMAND, snap, 1, &[]).0, NO_DATA);
    assert_eq!(f.request(17, [legacy, 1, 0], 0, &fields(&[0])).0, 0);
    assert_eq!(f.request(17, [camera, 1, 0], 0, &fields(&[3])).0, 0);
    assert_eq!(f.request(snapshot::COMMAND, [camera, -1, 2], 1, &[]).0, 0);

    let path = f.host.root.join("eye.frame");
    let file = fs::File::open(&path).unwrap();
    let mut projected = crate::eye_projection::Prediction {
        legacy: [0.15; 6],
        modern: [0.33; 30],
        modes: [None, Some(false)],
    };
    projected.write(&file).unwrap();
    assert_eq!(f.request(snapshot::COMMAND, snap, 1, &[]).0, NO_DATA);
    projected.modes[1] = Some(true);
    projected.write(&file).unwrap();
    assert_eq!(f.request(snapshot::COMMAND, snap, 1, &[]).0, 0);
    assert_eq!(f.request(17, [v2, 1, 0], 0, &fields(&[0])).0, 0);

    // Switching to model mode accepts the preceding bypass frame, without reviving
    // any post-first-set unmarked frames from a producer that has since restarted.
    assert_eq!(f.request(20, [v2, 0, 0], 0, &[0]).0, 0);
    producer.expect(V2, SetBypass(false));
    assert_eq!(f.request(snapshot::COMMAND, snap, 1, &[]).0, 0);
    projected.modes[1] = None;
    projected.write(&file).unwrap();
    assert_eq!(f.request(snapshot::COMMAND, snap, 1, &[]).0, NO_DATA);
    f.eye(102);
    projected.modes[1] = Some(true);
    projected.write(&file).unwrap();
    assert_eq!(f.request(snapshot::COMMAND, snap, 1, &[]).0, NO_DATA);
    projected.modes[1] = Some(false);
    projected.write(&file).unwrap();
    assert_eq!(f.request(snapshot::COMMAND, snap, 1, &[]).0, 0);
    assert_eq!(f.request(15, [v2, 0, 0], 1, &[]).0, 0);
    producer.expect(V2, Reset);
    let recreated = f.start(14);
    assert_eq!(
        f.request(17, [recreated, 1, 0], 0, &fields(&[0])).0,
        NO_DATA
    );
    projected.modes[1] = None;
    projected.write(&file).unwrap();
    assert_eq!(f.request(17, [recreated, 1, 0], 0, &fields(&[0])).0, 0);
}

mod lifecycle;

mod camera;
