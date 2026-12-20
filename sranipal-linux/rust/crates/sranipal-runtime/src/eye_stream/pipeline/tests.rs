use super::*;
use crate::{
    eye_parameters::HostedState,
    eye_stream::tests::binocular_gaze,
    module_registry::ModuleState::{self, *},
};
use sranipal_core::{eye::Version, gaze::GazeBank};

fn state(generation: u64, state: Option<ModuleState>) -> HostedState {
    HostedState {
        generation,
        state,
        camera_running: false,
        linked: false,
    }
}

fn sample(seq: u32) -> Associated {
    EyeEvents::new(Association::WearableOnly, true)
        .feed_message(
            &binocular_gaze(seq, if seq % 2 == 1 { 65536 } else { -65536 }).message,
            0,
        )
        .unwrap()
        .unwrap()
}

fn wearable() -> EyeFramePipeline {
    EyeFramePipeline::load(Association::WearableOnly, None, EyeBypass::default()).unwrap()
}

#[test]
fn camera_only_filters_active_samples_and_retains_history_across_release_and_rebind() {
    let mut pipeline = wearable();
    let shared = pipeline.camera.clone();
    let configure = |generation, next, should_clear| {
        let mut cleared = false;
        shared
            .lock()
            .unwrap()
            .configure(state(generation, next), || {
                cleared = true;
                Ok(())
            })
            .unwrap();
        assert_eq!(cleared, should_clear);
    };
    let mut continuous = CameraGaze::new(DEFAULT_SENSITIVITY).unwrap();
    let mut bank = GazeBank::new(DEFAULT_SENSITIVITY).unwrap();
    assert_eq!(shared.lock().unwrap().sensitivity(), Err(13));
    configure(7, Some(Running), true);
    shared.lock().unwrap().set(0.23).unwrap();
    bank.set_sensitivity(0.23).unwrap();

    for seq in 1..=12 {
        let running = match seq {
            4 => {
                configure(7, Some(Stopped), false);
                false
            }
            5 => {
                configure(7, Some(Released), true);
                false
            }
            6 => {
                configure(7, Some(Initialized), true);
                false
            }
            7 => {
                let mut replacement = wearable();
                replacement.camera = shared.clone();
                pipeline = replacement;
                configure(7, Some(Running), false);
                assert_eq!(shared.lock().unwrap().restore(0.23, true), Ok(0.));
                true
            }
            _ => true,
        };
        let mut source = sample(seq);
        let raw = source.verbose;
        let tick = u64::from(seq) * 8_000_000 + 999_999;
        let frame = pipeline
            .process_with_gaze(&mut source, &mut continuous, tick)
            .unwrap();
        assert_eq!(&frame.payload()[16..216], raw.as_slice());
        if running {
            let camera = frame.module_camera.unwrap();
            assert_eq!(camera.generation, 7);
            assert_eq!(camera.sequence, seq as i32);
            assert!(camera.image.is_none());
            assert_eq!(
                camera.verbose,
                bank.apply(&raw, crate::eye_stream::gaze::gaze_time(tick))
                    .unwrap()
            );
            if seq > 1 {
                assert_ne!(camera.verbose, raw);
            }
        } else {
            assert!(frame.module_camera.is_none());
        }
    }
    configure(7, None, true);
    assert_eq!(shared.lock().unwrap().set(0.4), Err(13));
    configure(8, Some(Running), true);
    assert_eq!(shared.lock().unwrap().sensitivity(), Ok(0.23));
    assert_eq!(shared.lock().unwrap().restore(0.23, false), Ok(0.));
    for seq in 13..=16 {
        let mut source = sample(seq);
        let raw = source.verbose;
        let frame = pipeline
            .process_with_gaze(&mut source, &mut continuous, u64::from(seq) * 8_000_000)
            .unwrap();
        assert_eq!(frame.module_camera.unwrap().verbose, raw);
    }
}

#[test]
fn restored_factors_are_idempotent_and_failed_clear_preserves_the_previous_camera() {
    let pipeline = wearable();
    let mut module = pipeline.camera.lock().unwrap();
    module
        .configure(state(1, Some(Running)), || Ok(()))
        .unwrap();
    let nan = f64::from_bits(0x7ff8_0000_0000_0042);
    assert_eq!(module.restore(nan, false), Ok(1.));
    assert_eq!(module.restore(nan, false), Ok(0.));
    assert_eq!(module.restore(nan, true), Ok(1.));
    assert_eq!(module.sensitivity().unwrap().to_bits(), nan.to_bits());
    assert_eq!(module.restore(nan, true), Ok(0.));
    assert_eq!(module.set(-0.5), Err(1));
    assert!(module
        .configure(state(2, Some(Created)), || Err(Error::Closed))
        .is_err());
    let source = sample(1);
    let camera = module
        .feed(&source, &source.verbose, 100_000_000, false)
        .unwrap()
        .unwrap();
    assert_eq!(camera.generation, 1);
    assert_eq!(module.restore(nan, true), Ok(0.));
}

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn predictor_retains_hosted_camera_gaze_and_continuous_source_is_independent() {
    let assets = crate::model_test_assets::root();
    let mut pipeline =
        EyeFramePipeline::load(Association::HtcBuffer, Some(&assets), EyeBypass::default())
            .unwrap();
    let camera_state = state(4, Some(Running));
    let predictor_state = HostedState {
        camera_running: true,
        linked: true,
        ..state(12, Some(Initialized))
    };
    pipeline
        .camera
        .lock()
        .unwrap()
        .configure(camera_state, || Ok(()))
        .unwrap();
    pipeline.camera.lock().unwrap().set(0.0).unwrap();
    for version in [Version::V1, Version::V2] {
        pipeline
            .processor
            .as_mut()
            .unwrap()
            .configure_hosted(version, predictor_state, |_| Ok(()))
            .unwrap();
    }
    let mut continuous = CameraGaze::new(DEFAULT_SENSITIVITY).unwrap();
    let mut held = None;
    for seq in 1..=3 {
        let mut source = sample(seq);
        let raw = source.verbose;
        let pixels: Arc<[u8]> = vec![seq as u8; eye_processing::IMAGE_BYTES].into();
        source.pixels = Some(pixels.clone());
        let out = pipeline
            .process_with_gaze(&mut source, &mut continuous, u64::from(seq) * 9_000_000)
            .unwrap();
        assert!(out.module_predictions.iter().all(Option::is_none));
        assert_eq!(
            &out.payload()[sranipal_core::eye_sdk::FRAME_BYTES..][..200],
            raw.as_slice()
        );
        let camera = out.module_camera.unwrap();
        assert!(Arc::ptr_eq(camera.image.as_ref().unwrap(), &pixels));
        if seq == 2 {
            assert_ne!(camera.verbose, raw);
            held = Some(camera);
        }
    }
    let held = held.unwrap();
    pipeline
        .camera
        .lock()
        .unwrap()
        .configure(state(4, Some(Stopped)), || Ok(()))
        .unwrap();
    let mut source = sample(4);
    let out = pipeline
        .process_with_gaze(&mut source, &mut continuous, 36_000_000)
        .unwrap();
    assert!(out.module_camera.is_none());
    for version in [Version::V1, Version::V2] {
        let running = HostedState {
            state: Some(Running),
            camera_running: false,
            ..predictor_state
        };
        pipeline
            .processor
            .as_mut()
            .unwrap()
            .configure_hosted(version, running, |update| {
                let eye_processing::ModuleUpdate::Publish(frame) = update else {
                    panic!("missing retained input")
                };
                assert_eq!(
                    (frame.sequence, frame.timestamp, frame.verbose),
                    (held.sequence, held.timestamp, held.verbose)
                );
                assert!(Arc::ptr_eq(&frame.image, held.image.as_ref().unwrap()));
                Ok(())
            })
            .unwrap();
    }
}
