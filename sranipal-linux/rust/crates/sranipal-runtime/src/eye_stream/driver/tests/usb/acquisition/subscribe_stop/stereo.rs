use super::super::*;
use crate::eye_startup::{ImageSubscription, LIMITED_IMAGE};

#[derive(Debug, Copy, Clone, PartialEq, Eq)]
enum Case {
    CancelBeforeImage,
    CancelImageAccepted,
    CancelImageDenied,
    ImageFailed,
    ImageUnplugged,
    ImageWriteShort,
}

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn cancellation_and_failures_after_wearable_acceptance_only_unsubscribe_confirmed_streams() {
    const GAZE: u32 = 0x505;
    for case in [
        Case::CancelBeforeImage,
        Case::CancelImageAccepted,
        Case::CancelImageDenied,
        Case::ImageFailed,
        Case::ImageUnplugged,
        Case::ImageWriteShort,
    ] {
        let root = Directory::new();
        let fault = if case == Case::ImageUnplugged {
            Fault::UnplugAfterInput
        } else {
            Fault::None
        };
        let (mut config, mut tracker) = setup(&root.0, fault);
        config.eye_image_assets = Some(crate::model_test_assets::root());
        handshake_catalogue(&mut tracker, true);
        let mut id = 8;
        if case != Case::CancelBeforeImage {
            queue_request(
                &mut tracker.usb,
                id,
                1220,
                &[LIMITED_IMAGE.to_le_bytes(), 0u32.to_le_bytes()].concat(),
                vec![],
            );
            id += 1;
            match case {
                Case::CancelImageDenied | Case::ImageFailed => {
                    let status = if case == Case::CancelImageDenied {
                        0x20000505
                    } else {
                        0x20000502
                    };
                    let rejection = Message {
                        words: [0x52, 8, 0, 1220, status],
                        payload: vec![],
                    }
                    .encode()
                    .unwrap();
                    *tracker.usb.fragments.back_mut().unwrap() =
                        wrap(&rejection, 1, false).unwrap();
                }
                Case::ImageUnplugged | Case::ImageWriteShort => {
                    tracker.usb.fragments.pop_back();
                    if case == Case::ImageWriteShort {
                        tracker.usb.writes.back_mut().unwrap().1 = Some(2);
                    }
                }
                _ => (),
            }
        }
        let uncertain = matches!(case, Case::ImageUnplugged | Case::ImageWriteShort);
        if !uncertain {
            if case == Case::CancelImageAccepted {
                queue_request(
                    &mut tracker.usb,
                    id,
                    1230,
                    &LIMITED_IMAGE.to_le_bytes(),
                    vec![],
                );
                id += 1;
            }
            queue_request(&mut tracker.usb, id, 1230, &GAZE.to_le_bytes(), vec![]);
            tracker.usb.channel_controls.push_back((0x42, 0));
        }
        let audit = tracker.audit.clone();
        let mut clock = checked_clock(&tracker.usb);
        let mut polls = 0;
        let report = run_generation(config, tracker, &mut clock, &mut || {
            polls += 1;
            assert!(polls < 100, "did not retire after {case:?}");
            let audit = audit.lock().unwrap();
            match case {
                Case::CancelBeforeImage => audit.bulk_requests.contains(&(7, 1220)),
                Case::CancelImageAccepted | Case::CancelImageDenied => {
                    audit.bulk_requests.contains(&(8, 1220))
                }
                _ => false,
            }
        });
        let expected = match case {
            Case::CancelBeforeImage => ImageSubscription::Canceled,
            Case::CancelImageAccepted => ImageSubscription::Active,
            Case::CancelImageDenied => ImageSubscription::Rejected { status: 0x20000505 },
            Case::ImageFailed => ImageSubscription::Rejected { status: 0x20000502 },
            _ => ImageSubscription::Negotiating,
        };
        assert_eq!(report.image_subscription, Some(expected), "{report:?}");
        assert_eq!(report.subscription_unconfirmed, uncertain, "{report:?}");
        assert_eq!(report.shutdown_acknowledged, !uncertain, "{report:?}");
        assert_eq!(
            report.outcome,
            match case {
                Case::ImageUnplugged => "disconnected",
                Case::ImageFailed | Case::ImageWriteShort => "error",
                _ => "stopped",
            },
            "{report:?}"
        );
        if case == Case::ImageFailed {
            assert_eq!(report.stage, "image_subscription");
            assert!(report.error.as_deref().unwrap().contains("0x20000502"));
        }
        assert_eq!(report.frames_published, 0);
        assert!(!root.0.join("frames/eye.frame").exists());
        assert_eq!(audit.lock().unwrap().closes, 1);
    }
}
