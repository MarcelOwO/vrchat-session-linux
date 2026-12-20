use super::*;

impl Producer {
    fn hosted(
        &self,
        version: sranipal_core::eye::Version,
        phase: Option<ModuleState>,
        camera: bool,
        linked: bool,
    ) -> u64 {
        let request = self.requests.recv_timeout(Duration::from_secs(2)).unwrap();
        let EyeParameter::Hosted(actual, state) = request else {
            panic!("unexpected producer request {request:?}")
        };
        assert_eq!(
            (actual, state.state, state.camera_running, state.linked),
            (version, phase, camera, linked)
        );
        assert!(state.generation > 0);
        state.generation
    }
}

fn mark_native(f: &Fixture) {
    crate::eye_modules::mark(
        &fs::File::open(f.host.root.join("eye.frame")).unwrap(),
        &[7; 16],
    )
    .unwrap();
}

#[test]
fn native_lifecycle_follows_true_registry_edges_even_without_any_bypass_requests() {
    use ModuleState::*;
    let mut f = Fixture::new();
    f.eye(1);
    mark_native(&f);
    let producer = Producer::new(&f.host.root);
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    let camera = f.start(11);
    let v2 = f.start(14);
    let generation = producer.hosted(V2, Some(Created), true, false);
    for phase in [Initialized, Running] {
        assert_eq!(producer.hosted(V2, Some(phase), true, false), generation);
    }
    // A marked camera must not fall back to continuous eyelids before its independent
    // predictor has received input. The camera itself is still readable.
    assert_eq!(f.request(17, [v2, 1, 0], 0, &fields(&[0])).0, NO_DATA);
    assert_eq!(f.request(17, [camera, 1, 0], 0, &fields(&[0])).0, 0);
    let other = &mut ClientState::default();
    assert_eq!(send(&f.host, other, 11, 12, [v2, 0, 0], 0, &[]).0, 0);
    assert_eq!(f.request(13, [v2, 0, 0], 0, &[]).0, 0);
    assert_eq!(f.request(16, [camera, v2, 0], 0, &[]).0, 0);
    assert_eq!(producer.hosted(V2, Some(Running), true, true), generation);
    assert_eq!(f.request(16, [camera, v2, 1], 0, &[]).0, 0);
    assert!(producer.requests.try_recv().is_err());
    assert_eq!(f.request(13, [camera, 0, 0], 0, &[]).0, 0);
    assert_eq!(producer.hosted(V2, Some(Running), false, true), generation);
    assert_eq!(f.request(12, [camera, 0, 0], 0, &[]).0, 0);
    assert_eq!(producer.hosted(V2, Some(Running), true, true), generation);
    assert_eq!(f.request(16, [camera, v2, -1], 0, &[]).0, 0);
    assert_eq!(producer.hosted(V2, Some(Running), true, false), generation);

    let legacy = f.start(12);
    let other_lifetime = producer.hosted(V1, Some(Created), true, false);
    assert_ne!(other_lifetime, generation);
    for phase in [Initialized, Running] {
        assert_eq!(
            producer.hosted(V1, Some(phase), true, false),
            other_lifetime
        );
    }
    assert_eq!(f.request(16, [camera, legacy, 1], 0, &[]).0, 0);
    assert_eq!(
        producer.hosted(V1, Some(Running), true, true),
        other_lifetime
    );
    assert_eq!(f.request(15, [camera, 0, 0], 0, &[]).0, 0);
    assert_eq!(
        producer.hosted(V1, Some(Running), false, false),
        other_lifetime
    );
    assert_eq!(producer.hosted(V2, Some(Running), false, false), generation);
    assert_eq!(f.request(2, [0; 3], 0, &[]).0, 0);
    assert_eq!(producer.hosted(V1, None, false, false), other_lifetime);
    assert_eq!(producer.hosted(V2, None, false, false), generation);
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    f.start(14);
    assert_ne!(producer.hosted(V2, Some(Created), false, false), generation);
}

#[test]
fn actual_reinitialization_transitions_survive_a_producer_socket_outage() {
    use ModuleState::*;
    let mut f = Fixture::new();
    f.eye(1);
    mark_native(&f);
    let producer = Producer::new(&f.host.root);
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    let camera = f.start(11);
    let id = f.start(12);
    let generation = producer.hosted(V1, Some(Created), true, false);
    producer.hosted(V1, Some(Initialized), true, false);
    producer.hosted(V1, Some(Running), true, false);
    assert_eq!(f.request(16, [camera, id, 1], 0, &[]).0, 0);
    producer.hosted(V1, Some(Running), true, true);
    assert_eq!(f.request(20, [id, 0, 0], 0, &[1]).0, 0);
    producer.expect(V1, SetBypass(true));
    let before = f.host.hosted_read(12).unwrap();
    drop(producer);
    for cmd in [13, 14, 11, 12] {
        assert_eq!(f.request(cmd, [id, 0, 0], 0, &[]).0, 0);
    }
    assert!(f.host.hosted_read(12).is_none());
    let replacement = Producer::new(&f.host.root);
    f.host.refresh_predictors();
    for phase in [Stopped, Released, Initialized, Running] {
        assert_eq!(replacement.hosted(V1, Some(phase), true, true), generation);
    }
    replacement.expect(V1, SetBypass(true));
    let after = f.host.hosted_read(12).unwrap();
    assert_eq!(after.generation, before.generation);
    assert!(after.initialized_ns > before.initialized_ns);
    assert_eq!(f.request(2, [0; 3], 0, &[]).0, 0);
    replacement.hosted(V1, None, false, false);
    assert!(replacement.requests.try_recv().is_err());
}

#[test]
fn held_capture_accepts_setup_then_delivers_all_transitions_when_acquisition_resumes() {
    use ModuleState::*;
    let mut f = Fixture::new();
    f.eye(1);
    mark_native(&f);
    let held = Server::bind(&f.host.root).unwrap();
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    let id = f.start(12);
    // The socket has not been serviced yet. Setup completed and model output is gated.
    assert!(f.host.hosted_read(12).is_none());
    assert_eq!(f.request(17, [id, 1, 0], 0, &fields(&[0])).0, NO_DATA);
    let resumed = Producer::on(held);
    f.host.refresh_predictors();
    let generation = resumed.hosted(V1, Some(Created), false, false);
    for phase in [Initialized, Running] {
        assert_eq!(resumed.hosted(V1, Some(phase), false, false), generation);
    }
    assert_eq!(f.host.hosted_read(12).unwrap().generation, generation);
}

#[test]
fn older_producer_can_take_over_even_if_last_native_camera_inode_survived() {
    use ModuleState::*;
    let mut f = Fixture::new();
    f.eye(1);
    mark_native(&f);
    let older = Producer::new(&f.host.root);
    older.fail_next.store(1, Ordering::Release);
    assert_eq!(f.request(1, [0; 3], 0, &[]).0, 0);
    let id = f.start(12);
    let generation = older.hosted(V1, Some(Created), false, false);
    assert!(!f.host.hosted.native(&f.host.root));
    // An older producer's next publication is unmarked; existing getters retain
    // their file adapter and explicit legacy parameter calls continue to work.
    fs::remove_file(f.host.root.join("eye.frame")).unwrap();
    f.eye(2);
    assert_eq!(f.request(17, [id, 1, 0], 0, &fields(&[0])).0, 0);
    assert_eq!(f.request(20, [id, 0, 0], 0, &[1]).0, 0);
    older.expect(V1, SetBypass(true));
    assert!(older.requests.try_recv().is_err());
    drop(older);
    mark_native(&f);
    let native = Producer::new(&f.host.root);
    f.host.refresh_predictors();
    for phase in [Initialized, Running] {
        assert_eq!(native.hosted(V1, Some(phase), false, false), generation);
    }
    native.expect(V1, SetBypass(true));
}
