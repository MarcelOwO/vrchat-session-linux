use super::*;
use crate::eye_events::{Association, EyeEvents};
use crate::eye_stream::tests::varying_gaze;
use std::{
    io::Write,
    os::unix::net::{UnixListener, UnixStream},
};

pub(super) fn queue(root: &Path, operation: u32, value: f64) -> UnixStream {
    let mut client = UnixStream::connect(root.join("frames/eye-parameters.sock")).unwrap();
    client
        .set_read_timeout(Some(Duration::from_millis(500)))
        .unwrap();
    client
        .write_all(
            &[
                b"SRPARAM1".as_slice(),
                &operation.to_le_bytes(),
                &value.to_le_bytes(),
            ]
            .concat(),
        )
        .unwrap();
    client
}

#[test]
fn parameter_socket_changes_the_live_wearable_pipeline_and_retires_with_the_camera() {
    let tmp = Directory::new();
    let source: Vec<_> = [3000, 8000, 17000, 29000, 39000, 50000]
        .into_iter()
        .enumerate()
        .map(|(n, fixed)| varying_gaze(n as u32 + 41, fixed))
        .collect();
    let mut decoder = EyeEvents::new(Association::WearableOnly, true);
    let expected: Vec<_> = source
        .iter()
        .map(|packet| {
            decoder
                .feed_message(&packet.message, 0)
                .unwrap()
                .unwrap()
                .verbose
        })
        .collect();
    let inputs: Vec<_> = source
        .iter()
        .enumerate()
        .map(|(n, p)| (n as u32 + 41, p.message.encode().unwrap()))
        .collect();
    let mut pending: Vec<(UnixStream, i32, f64)> = Vec::new();
    let (report, _) = frames(&tmp.0, Fault::None, &inputs, |n| {
        let bytes = fs::read(tmp.0.join("frames/eye.frame")).unwrap();
        let verbose = &bytes[24 + 16..24 + 16 + 200];
        if n == 3 {
            assert_ne!(verbose, &expected[n]);
        } else {
            assert_eq!(verbose, &expected[n]);
        }
        for (mut client, status, value) in pending.drain(..) {
            let mut response = [0; 12];
            client.read_exact(&mut response).unwrap();
            assert_eq!(
                i32::from_le_bytes(response[..4].try_into().unwrap()),
                status
            );
            assert_eq!(f64::from_le_bytes(response[4..].try_into().unwrap()), value);
        }
        match n {
            0 => {
                pending.push((queue(&tmp.0, 1, 0.), 0, 0.007));
                // This wearable fixture omits pupil positions. A need-calibration request must fail.
                pending.push((queue(&tmp.0, 3, 0.), 13, 0.));
                // A healthy wearable-only session has no predictor to configure.
                for operation in 4..=9 {
                    pending.push((
                        queue(&tmp.0, operation, if operation < 6 { 1. } else { 0. }),
                        13,
                        0.,
                    ));
                }
            }
            1 => pending.push((queue(&tmp.0, 2, 0.), 0, 0.)),
            3 => pending.push((queue(&tmp.0, 2, 1.), 0, 1.)),
            4 => pending.push((queue(&tmp.0, 1, 0.), 0, 1.)),
            _ => (),
        }
    });
    assert!(pending.is_empty());
    assert_eq!(report.gaze_sensitivity, Some(1.));
    assert!(!tmp.0.join("frames/eye-parameters.sock").exists());
}

#[test]
fn occupied_parameter_endpoint_shuts_down_the_subscribed_device_and_keeps_other_owner() {
    let root = Directory::new();
    let (config, mut kernel) = setup(&root.0, Fault::None);
    handshake(&mut kernel);
    queue_request(&mut kernel.usb, 8, 1230, &0x505u32.to_le_bytes(), vec![]);
    kernel.usb.channel_controls.push_back((0x42, 0));
    let mut clock = checked_clock(&kernel.usb);
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&config.frame_dir)
        .unwrap();
    let path = config.frame_dir.join("eye-parameters.sock");
    let _other = UnixListener::bind(&path).unwrap();
    let frame = config.frame_dir.join("eye.frame");
    let report = run_generation(config, kernel, &mut clock, &mut || false);
    assert_eq!((report.stage, report.outcome), ("eye_parameters", "error"));
    assert!(report.error.is_some() && report.shutdown_acknowledged);
    assert!(path.exists() && !frame.exists() && report.frames_published == 0);
}

#[test]
fn requested_sync_samples_each_usb_clock_and_retires_the_socket_with_its_device() {
    for fault in [Fault::None, Fault::LegacyClock] {
        let tmp = Directory::new();
        let data = [41, 42, 43].map(|seq| (seq, gaze(seq)[8..].to_vec()));
        let socket = tmp.0.join("frames/eye-timesync.sock");
        let mut pending = None;
        let (_, audit) = frames(&tmp.0, fault, &data, |n| match n {
            0 => {
                let mut client = UnixStream::connect(&socket).unwrap();
                client
                    .set_read_timeout(Some(Duration::from_millis(500)))
                    .unwrap();
                client
                    .write_all(b"SRPARAM1\x04\0\0\0\0\0\0\0\0\0\0\0")
                    .unwrap();
                pending = Some(client);
            }
            2 => {
                let mut response = [0xff; 12];
                pending.take().unwrap().read_exact(&mut response).unwrap();
                assert_eq!(response, [0; 12]);
            }
            _ => (),
        });
        let controls = audit["vendor_control_type_and_request"].as_array().unwrap();
        // The first four transfers negotiate the channel; the last closes it.
        let sampling = &controls[4..controls.len() - 1];
        let read = if fault == Fault::LegacyClock {
            0x45
        } else {
            0x46
        };
        assert_eq!(
            sampling
                .iter()
                .filter(|c| **c == serde_json::json!([0xc1, read]))
                .count(),
            2
        );
        assert!(!socket.exists());
    }
}
