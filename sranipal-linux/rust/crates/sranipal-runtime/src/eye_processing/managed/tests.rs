use super::*;
use crate::eye_processing::{EyeBypass, EyeProcessor, IMAGE_BYTES};
use ModuleState::*;

fn state(generation: u64, state: ModuleState) -> HostedState {
    HostedState {
        generation,
        state: Some(state),
        camera_running: true,
        linked: true,
    }
}

fn measured(sequence: i32) -> [u8; VERBOSE_BYTES] {
    let mut row = [0; VERBOSE_BYTES];
    row[0] = 1 | 8;
    row[48] = 1 | 8;
    row[36..40].copy_from_slice(&(sequence as f32 / 128.).to_le_bytes());
    row[84..88].copy_from_slice(&(1. - sequence as f32 / 128.).to_le_bytes());
    row
}

fn raw(sequence: i32) -> [f32; 5] {
    [0.9, sequence as f32 / 128., 0.64, 0.72, 0.84]
}

fn feed(modules: &mut ManagedPredictors, sequence: i32) -> [Option<HostedPrediction>; 2] {
    let verbose = measured(sequence);
    modules.feed(
        &verbose,
        sequence,
        sequence * 11,
        || vec![sequence as u8; IMAGE_BYTES].into(),
        Some(raw(sequence)),
    )
}

fn publication(event: ModuleUpdate) -> HostedPrediction {
    let ModuleUpdate::Publish(frame) = event else {
        panic!("missing queued prediction")
    };
    *frame
}

fn verify(frame: &HostedPrediction, version: Version, sequence: i32, expected: &[f32]) {
    assert_eq!(frame.version, version);
    assert_eq!(frame.sequence, sequence);
    assert_eq!(frame.timestamp, sequence * 11);
    assert_eq!(frame.verbose, measured(sequence));
    assert!(frame.image.iter().all(|&pixel| pixel == sequence as u8));
    assert_eq!(frame.image.len(), IMAGE_BYTES);
    assert_eq!(&frame.values[..expected.len()], expected);
}

#[test]
fn a_real_start_consumes_the_oldest_retained_input_with_its_exact_camera() {
    let mut modules = ManagedPredictors::default();
    let mut legacy = EyePostprocessor::new();
    let mut modern = EyePostprocessor::new();
    let mut expected = |v, seq| match v {
        Version::V1 => legacy.step(v, &raw(seq), [true, true]).unwrap(),
        Version::V2 => modern.step(v, &raw(seq), [true, true]).unwrap(),
    };
    for version in [Version::V1, Version::V2] {
        modules.configure(version, state(7, Initialized));
    }
    for seq in 1..=3 {
        assert!(feed(&mut modules, seq).iter().all(Option::is_none));
    }
    let v = Version::V1;
    let frame = publication(modules.configure(v, state(7, Running)));
    verify(&frame, v, 2, &expected(v, 2)[..6]);
    assert_eq!(frame.mode, None);
    assert!(matches!(
        modules.configure(v, state(7, Running)),
        ModuleUpdate::Keep
    ));
    let [Some(frame), None] = feed(&mut modules, 4) else {
        panic!()
    };
    verify(&frame, v, 3, &expected(v, 3)[..6]);
    let mut off = state(7, Running);
    off.linked = false;
    modules.configure(v, off);
    let mut stopped_camera = state(7, Initialized);
    stopped_camera.camera_running = false;
    modules.configure(Version::V2, stopped_camera);
    for seq in [5, 6] {
        assert!(feed(&mut modules, seq).iter().all(Option::is_none));
    }
    off.state = Some(Stopped);
    modules.configure(v, off);
    off.state = Some(Running);
    verify(
        &publication(modules.configure(v, off)),
        v,
        4,
        &expected(v, 4)[..6],
    );
    stopped_camera.state = Some(Running);
    let frame = publication(modules.configure(Version::V2, stopped_camera));
    verify(&frame, Version::V2, 3, &expected(Version::V2, 3));
}

#[test]
fn release_retains_queue_initialize_resets_history_and_new_lifetime_discards_both() {
    let v = Version::V2;
    let mut modules = ManagedPredictors::default();
    modules.configure(v, state(1, Running));
    for seq in 1..=32 {
        assert!(feed(&mut modules, seq)[1].is_some());
    }
    let history = *modules.branch(v).as_ref().unwrap().numerical.state();
    let prior = modules.branch(v).as_ref().unwrap().values;
    modules.set_bypass(v, true);
    let frame = feed(&mut modules, 33)[1].take().unwrap();
    verify(&frame, v, 33, &bypassed(prior, &measured(33)));
    assert_eq!(frame.mode, Some(true));
    assert_eq!(
        *modules.branch(v).as_ref().unwrap().numerical.state(),
        history
    );
    modules.configure(v, state(1, Stopped));
    feed(&mut modules, 34);
    assert!(matches!(
        modules.configure(v, state(1, Released)),
        ModuleUpdate::Clear
    ));
    feed(&mut modules, 35);
    feed(&mut modules, 36);
    modules.configure(v, state(1, Initialized));
    assert_eq!(
        modules.branch(v).as_ref().unwrap().numerical.state(),
        EyePostprocessor::new().state()
    );
    let frame = publication(modules.configure(v, state(1, Running)));
    verify(&frame, v, 35, &bypassed([0.; 30], &measured(35)));
    assert_eq!(frame.mode, Some(true));
    modules.set_bypass(v, false);
    let frame = feed(&mut modules, 37)[1].take().unwrap();
    verify(
        &frame,
        v,
        36,
        &EyePostprocessor::new()
            .step(v, &raw(36), [true, true])
            .unwrap(),
    );
    assert_eq!(frame.mode, Some(false));
    assert!(matches!(
        modules.configure(v, state(2, Running)),
        ModuleUpdate::Clear
    ));
    let frame = feed(&mut modules, 38)[1].take().unwrap();
    verify(
        &frame,
        v,
        38,
        &EyePostprocessor::new()
            .step(v, &raw(38), [true, true])
            .unwrap(),
    );
    assert_eq!((frame.generation, frame.mode), (2, None));
    modules.configure(
        v,
        HostedState {
            state: None,
            ..state(2, Running)
        },
    );
    assert!(feed(&mut modules, 39).iter().all(Option::is_none));
}

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn real_model_is_shared_and_failed_start_publication_can_be_retried() {
    let assets = crate::model_test_assets::root();
    let mut model = EyeProcessor::load(&assets).unwrap();
    for version in [Version::V1, Version::V2] {
        model
            .configure_hosted(version, state(8, Initialized), |_| Ok(()))
            .unwrap();
    }
    let bypass = EyeBypass {
        legacy: true,
        v2: true,
    };
    let pixels = vec![126; IMAGE_BYTES];
    for seq in [11, 12] {
        let result = model
            .process(&measured(seq), seq, seq * 11, Some(&pixels), bypass)
            .unwrap();
        assert!(result.raw.is_some());
        assert!(result.module_predictions.iter().all(Option::is_none));
    }
    let v = Version::V1;
    let failed = model.configure_hosted(v, state(8, Running), |update| {
        assert_eq!(publication(update).sequence, 11);
        Err(crate::Error::Invalid("injected publication failure"))
    });
    assert!(failed.is_err());
    model
        .configure_hosted(v, state(8, Running), |update| {
            assert_eq!(publication(update).sequence, 11);
            Ok(())
        })
        .unwrap();
    model
        .configure_hosted(Version::V2, state(8, Running), |update| {
            assert_eq!(publication(update).sequence, 11);
            Ok(())
        })
        .unwrap();
    let frame = model
        .process(&measured(13), 13, 143, Some(&pixels), bypass)
        .unwrap();
    let [Some(left), Some(right)] = frame.module_predictions else {
        panic!()
    };
    assert!(Arc::ptr_eq(&left.image, &right.image));
    assert_eq!((left.sequence, right.sequence), (12, 12));
    assert_eq!((model.model_runs(), model.cache_hits()), (1, 2));
}

#[test]
fn failing_numerical_input_is_retained_while_the_other_module_advances() {
    let mut modules = ManagedPredictors::default();
    for v in [Version::V1, Version::V2] {
        modules.configure(v, state(1, Running));
    }
    modules.set_bypass(Version::V1, true);
    let verbose = measured(1);
    let fresh = *EyePostprocessor::new().state();
    let [legacy, modern] = modules.feed(
        &verbose,
        1,
        11,
        || vec![1; IMAGE_BYTES].into(),
        Some([f32::NAN; 5]),
    );
    assert_eq!(legacy.unwrap().sequence, 1);
    assert!(modern.is_none());
    let b = modules.branch(Version::V2).as_ref().unwrap();
    assert_eq!(*b.numerical.state(), fresh);
    assert_eq!(b.inputs.len(), 1);
    let [legacy, modern] = feed(&mut modules, 2);
    assert_eq!(legacy.unwrap().sequence, 2);
    assert!(modern.is_none());
    let [legacy, modern] = feed(&mut modules, 3);
    assert_eq!(legacy.unwrap().sequence, 3);
    assert_eq!(modern.unwrap().sequence, 2);
}
