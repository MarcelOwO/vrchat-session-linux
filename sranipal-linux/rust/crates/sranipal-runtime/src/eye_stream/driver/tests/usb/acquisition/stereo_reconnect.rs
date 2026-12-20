//! Keep the user's calibrated predictor history across verified reattachments,
//! including one generation where the device exposes only wearable gaze.
use super::*;
use crate::{
    eye_device::run_reserved_generation,
    eye_processing::{EyeBypass, EyeProcessor, IMAGE_BYTES},
    eye_stream::tests::{image, wearable},
    eye_supervisor::{supervise, RecoveryConfig, RecoveryMode},
    file_callback_frames::read_sdk_fields,
};
use sranipal_core::{eye::Version, eye_sdk::FRAME_BYTES, gaze::VERBOSE_BYTES, wire::Packet};

fn queue_event(tracker: &mut Tracker, event: Packet) {
    let transfer = wrap(&event.message.encode().unwrap(), 1, false).unwrap();
    tracker
        .usb
        .fragments
        .extend(transfer.chunks(8192).map(<[u8]>::to_vec));
}

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn reconnect_preserves_prediction_history_and_discards_retired_camera_images() {
    let dir = Directory::new();
    let assets = crate::model_test_assets::root();
    let (mut config, first) = setup(&dir.0, Fault::None);
    config.eye_image_assets = Some(assets.clone());
    let mut reference = EyeProcessor::load(&assets).unwrap();
    let clock = first.usb.clock_ns.clone();
    let mut now = checked_clock(&first.usb);
    let mut attempt = 0;
    let report = supervise(
        config,
        RecoveryConfig {
            mode: RecoveryMode::AfterStreaming,
            max_retries: 2,
            interval: Duration::from_millis(1),
        },
        &mut now,
        &mut || false,
        std::thread::sleep,
        |config, bound, output, now, _| {
            attempt += 1;
            assert!(attempt <= 3);
            if attempt > 1 {
                assert_eq!(bound.unwrap().unit_serial, "unit");
            }
            let mut tracker = Tracker {
                usb: Usb {
                    clock_ns: clock.clone(),
                    ..Default::default()
                },
                fault: if attempt == 3 {
                    Fault::None
                } else {
                    Fault::UnplugAfterInput
                },
                audit: Default::default(),
            };
            let stereo = attempt != 2;
            handshake_catalogue(&mut tracker, stereo);
            if stereo {
                queue_request(
                    &mut tracker.usb,
                    8,
                    1220,
                    &[0x50bu32.to_le_bytes(), 0u32.to_le_bytes()].concat(),
                    vec![],
                );
                if attempt == 1 {
                    for eye in [0, 1] {
                        queue_event(&mut tracker, image(eye, 2, 110));
                    }
                } else {
                    // First frame must start with the new camera's empty image.
                    queue_event(&mut tracker, wearable(1));
                    for (eye, level) in [(0, 30), (1, 240)] {
                        queue_event(&mut tracker, image(eye, 2, level));
                    }
                }
            }
            let count = if attempt == 1 { 35 } else { 2 };
            for seq in (if attempt == 3 { 2 } else { 1 })..=count {
                queue_event(&mut tracker, wearable(seq));
            }
            if attempt == 3 {
                queue_request(&mut tracker.usb, 9, 1230, &0x50bu32.to_le_bytes(), vec![]);
                queue_request(&mut tracker.usb, 10, 1230, &0x505u32.to_le_bytes(), vec![]);
                tracker.usb.channel_controls.push_back((0x42, 0));
            }
            let frame_dir = config.frame_dir.clone();
            let frame = frame_dir.join("eye.frame");
            let mut pending = None;
            let mut seen = 0;
            let report = run_reserved_generation(config, tracker, output, now, &mut || {
                if let Ok(frame) = fs::read(&frame) {
                    let payload = &frame[24..];
                    let seq = u32::from_le_bytes(payload[4..8].try_into().unwrap());
                    if seq != seen {
                        assert_eq!(seq, seen + 1);
                        seen = seq;
                        if let Some((mut client, status, value)) = pending.take() {
                            let mut reply = [0; 12];
                            std::io::Read::read_exact(&mut client, &mut reply).unwrap();
                            assert_eq!(i32::from_le_bytes(reply[..4].try_into().unwrap()), status);
                            assert_eq!(f64::from_le_bytes(reply[4..].try_into().unwrap()), value);
                        }
                        if stereo {
                            let verbose = payload[FRAME_BYTES..FRAME_BYTES + VERBOSE_BYTES]
                                .try_into()
                                .unwrap();
                            let offset = FRAME_BYTES + VERBOSE_BYTES + 24;
                            let pixels = &payload[offset..offset + IMAGE_BYTES];
                            let stamp = i32::from_le_bytes(payload[8..12].try_into().unwrap());
                            assert_eq!(pixels.iter().all(|&p| p == 0), attempt == 3 && seq == 1);
                            let expected = reference
                                .process(
                                    verbose,
                                    seq as i32,
                                    stamp,
                                    Some(pixels),
                                    EyeBypass::default(),
                                )
                                .unwrap();
                            assert!(
                                payload == expected.payload(),
                                "history differed for generation {attempt} frame {seq}"
                            );
                            let legacy = expected.legacy.unwrap();
                            let modern = expected.processed.unwrap();
                            let (hosted_legacy, hosted_modern) = expected
                                .hosted
                                .map(|p| (p.legacy, p.modern))
                                .unwrap_or((legacy, modern));
                            for (kind, values) in [
                                (12, hosted_legacy.as_slice()),
                                (14, hosted_modern.as_slice()),
                            ] {
                                let data =
                                    read_sdk_fields(&frame_dir, kind, &[0]).unwrap().unwrap();
                                assert_eq!(
                                    data[0],
                                    values
                                        .iter()
                                        .flat_map(|v| v.to_le_bytes())
                                        .collect::<Vec<_>>(),
                                    "module {kind} differed for generation {attempt} frame {seq}"
                                );
                            }
                            if attempt == 3 && seq == 1 {
                                assert_ne!(
                                    legacy, hosted_legacy,
                                    "legacy bypass survived the wearable interval"
                                );
                                assert_ne!(
                                    modern, hosted_modern,
                                    "v2 bypass survived the wearable interval"
                                );
                            }
                        } else {
                            assert_eq!(payload.len(), FRAME_BYTES + VERBOSE_BYTES);
                        }
                        let control = match (attempt, seq) {
                            (1, 28) => Some((4, Version::V1, true)),
                            (1, 32) => Some((5, Version::V2, true)),
                            // This request is rejected without changing the held v2 selection.
                            (2, 1) => Some((5, Version::V2, false)),
                            (3, 1) => Some((4, Version::V1, false)),
                            _ => None,
                        };
                        if let Some((op, version, enabled)) = control {
                            let value = f64::from(enabled);
                            pending = Some((
                                parameters::queue(&dir.0, op, value),
                                if stereo { 0 } else { 13 },
                                if stereo { value } else { 0. },
                            ));
                            if stereo {
                                reference.set_hosted_bypass(version, enabled);
                            }
                        }
                    }
                }
                attempt == 3 && seen == count
            });
            assert_eq!(seen, count, "{report:?}");
            assert!(pending.is_none());
            assert_eq!(
                (
                    report.stereo_pairs,
                    report.image_model_runs,
                    report.image_cache_hits
                ),
                match attempt {
                    1 => (1, 1, 34),
                    2 => (0, 0, 0),
                    _ => (1, 2, 0),
                }
            );
            assert!(!frame.exists());
            report
        },
    );
    assert_eq!(report.outcome, "stopped", "{report:?}");
    assert!(report.shutdown_acknowledged);
    assert_eq!((report.generations, report.total_frames_published), (3, 39));
}

#[test]
fn invalid_eye_assets_abort_before_usb_acquisition_or_hid_wake() {
    let dir = Directory::new();
    let (mut config, tracker) = setup(&dir.0, Fault::None);
    let audit = tracker.audit.clone();
    config.eye_image_assets = Some(dir.0.join("missing-model"));
    let mut clock = checked_clock(&tracker.usb);
    let direct = run_generation(config.clone(), tracker, &mut clock, &mut || false);
    let hosted = supervise(
        config,
        RecoveryConfig::default(),
        &mut clock,
        &mut || false,
        |_| panic!("unexpected retry"),
        |_, _, _, _, _| panic!("attempted hardware access with an invalid eye model"),
    );
    for report in [direct, hosted] {
        assert_eq!(report.stage, "load_eye_model");
        assert_eq!(report.outcome, "error");
        assert!(report.error.is_some());
        assert!(!report.established);
    }
    assert!(audit.lock().unwrap().opens.is_empty());
    assert!(!dir.0.join("frames/eye.frame").exists());
}
