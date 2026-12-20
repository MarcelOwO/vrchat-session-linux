use super::*;
use std::os::unix::fs::{symlink, PermissionsExt};
struct Dir(PathBuf);
impl Dir {
    fn new() -> Self {
        let p = std::env::temp_dir().join(format!(
            "sr-runtime-test-{}-{}",
            std::process::id(),
            TEMP_ID.fetch_add(1, Ordering::Relaxed)
        ));
        fs::DirBuilder::new().mode(0o700).create(&p).unwrap();
        Self(p)
    }
}
impl Drop for Dir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn batch() -> Batch {
    Batch {
        sequence: -1,
        timestamp: 123,
        legacy: Some([0.5; 27]),
        modern: Some([0.25; 60]),
        pixels: vec![17; 320000],
        raw: [0.9; 30],
        expressions_active: true,
    }
}
#[test]
fn opened_facial_source_is_available_before_its_first_frame() {
    use crate::file_callback_frames::{family_ready, read_sdk_fields};

    let d = Dir::new();
    let mut warm = batch();
    warm.modern = None;
    let files = Publisher::new(&d.0, Versions::V1, true).unwrap();
    let mut legacy = FacialOutputs::new(files, &d.0, "legacy camera", false).unwrap();
    let files = Publisher::new(&d.0, Versions::V2, false).unwrap();
    let mut modern = FacialOutputs::new(files, &d.0, "modern camera", false).unwrap();

    let ready = || [9, 10, 15].map(|kind| family_ready(&d.0, kind));
    assert_eq!(ready(), [false, false, false]);
    legacy.begin_generation().unwrap();
    assert_eq!(ready(), [true, true, false]);
    assert!(read_sdk_fields(&d.0, 10, &[3, 0]).unwrap().is_none());
    modern.begin_generation().unwrap();
    assert_eq!(ready(), [true, true, true]);
    legacy.invalidate().unwrap();
    assert_eq!(ready(), [true, false, true]);
    legacy.begin_generation().unwrap();
    modern.close().unwrap();
    assert_eq!(ready(), [true, true, false]);

    legacy
        .publish(&warm, crate::monotonic_ns().unwrap())
        .unwrap();
    assert_eq!(
        read_sdk_fields(&d.0, 10, &[2]).unwrap().unwrap()[0],
        warm.sequence.to_le_bytes()
    );
    // Simulate an interrupted or stale frame source after it has started.
    fs::remove_file(d.0.join("lip-v1.frame")).unwrap();
    assert_eq!(ready(), [false, false, false]);
    legacy.close().unwrap();
    assert_eq!(ready(), [false, false, false]);

    let files = Publisher::new(&d.0, Versions::Both, true).unwrap();
    let mut both = FacialOutputs::new(files, &d.0, "combined camera", false).unwrap();
    both.begin_generation().unwrap();
    assert_eq!(ready(), [true, true, true]);
    drop(both); // A producer exit also retires a cold camera without a first frame.
    assert_eq!(ready(), [false, false, false]);
}

#[test]
fn packets_match_sdk_wire_and_cleanup_keeps_lock_inodes() {
    let d = Dir::new();
    let mut p = Publisher::new(&d.0, Versions::Both, true).unwrap();
    p.publish(&batch(), 1234).unwrap();
    for (name, kind, size) in [("lip", 3, 320248), ("lip-v1", 4, 320116)] {
        let raw = fs::read(d.0.join(format!("{name}.frame"))).unwrap();
        assert_eq!(&raw[..8], b"SRLINUX1");
        assert_eq!(&raw[8..12], &(kind as u32).to_le_bytes());
        assert_eq!(&raw[12..16], &(size as u32).to_le_bytes());
        assert_eq!(&raw[16..24], &1234u64.to_le_bytes());
        assert_eq!(raw.len(), 24 + size);
        assert_eq!(&raw[24..32], &[255, 255, 255, 255, 123, 0, 0, 0]);
        assert_eq!(*raw.last().unwrap(), 17);
        assert_eq!(
            fs::metadata(d.0.join(format!("{name}.frame")))
                .unwrap()
                .mode()
                & 0o777,
            0o600
        );
    }
    let inode = fs::metadata(d.0.join(".lip.lock")).unwrap().ino();
    p.close().unwrap();
    assert!(!d.0.join("lip.frame").exists());
    assert!(!d.0.join("lip-v1.frame").exists());
    assert_eq!(fs::metadata(d.0.join(".lip.lock")).unwrap().ino(), inode);
    assert!(p.publish(&batch(), 1).is_err());
    Publisher::new(&d.0, Versions::Both, false).unwrap();
}
#[test]
fn partial_lock_failure_keeps_frames_and_releases_first_lock() {
    let d = Dir::new();
    let mut first = Publisher::new(&d.0, Versions::V1, false).unwrap();
    let mut b = batch();
    b.modern = None;
    first.publish(&b, 1).unwrap();
    fs::write(d.0.join("lip.frame"), b"stale").unwrap();
    assert!(matches!(
        Publisher::new(&d.0, Versions::Both, false),
        Err(Error::WriterBusy(_))
    ));
    assert!(d.0.join("lip-v1.frame").exists());
    assert_eq!(fs::read(d.0.join("lip.frame")).unwrap(), b"stale");
    let _second = Publisher::new(&d.0, Versions::V2, false).unwrap();
}
#[test]
fn invalidate_removes_only_owned_inodes() {
    let d = Dir::new();
    let mut p = Publisher::new(&d.0, Versions::Both, false).unwrap();
    p.publish(&batch(), 1).unwrap();
    fs::write(d.0.join("external"), b"external").unwrap();
    fs::rename(d.0.join("external"), d.0.join("lip.frame")).unwrap();
    p.invalidate().unwrap();
    assert_eq!(fs::read(d.0.join("lip.frame")).unwrap(), b"external");
    assert!(!d.0.join("lip-v1.frame").exists());
    assert!(matches!(
        Publisher::new(&d.0, Versions::Both, false),
        Err(Error::WriterBusy(_))
    ));
    p.close().unwrap();
    assert!(d.0.join("lip.frame").exists());
}
#[test]
fn unsafe_locks_and_directory_are_rejected() {
    for how in [0, 1, 2, 3] {
        let d = Dir::new();
        let lock = d.0.join(".lip.lock");
        match how {
            0 => {
                fs::set_permissions(&d.0, fs::Permissions::from_mode(0o777)).unwrap();
            }
            1 => {
                symlink("absent", &lock).unwrap();
            }
            2 => {
                fs::write(&lock, []).unwrap();
                fs::hard_link(&lock, d.0.join("other")).unwrap();
            }
            _ => {
                fs::write(&lock, []).unwrap();
                fs::set_permissions(&lock, fs::Permissions::from_mode(0o666)).unwrap();
            }
        }
        assert!(Publisher::new(&d.0, Versions::V2, false).is_err());
    }
}
#[test]
fn second_rename_failure_invalidates_first_version_and_removes_temp() {
    let d = Dir::new();
    let mut p = Publisher::new(&d.0, Versions::Both, false).unwrap();
    fs::create_dir(d.0.join("lip.frame")).unwrap();
    assert!(p.publish(&batch(), 1).is_err());
    assert!(!d.0.join("lip-v1.frame").exists());
    assert!(fs::read_dir(&d.0).unwrap().all(|x| !x
        .unwrap()
        .file_name()
        .to_string_lossy()
        .starts_with(".frame-")));
}
#[test]
fn invalid_batches_do_not_replace_either_output() {
    let d = Dir::new();
    let mut p = Publisher::new(&d.0, Versions::Both, false).unwrap();
    p.publish(&batch(), 1).unwrap();
    let before = fs::read(d.0.join("lip-v1.frame")).unwrap();
    let mut bad = batch();
    bad.modern.as_mut().unwrap()[0] = f32::NAN;
    assert!(p.publish(&bad, 2).is_err());
    assert_eq!(fs::read(d.0.join("lip-v1.frame")).unwrap(), before);
    bad = batch();
    bad.legacy = None;
    assert!(p.publish(&bad, 2).is_err());
}
mod ports;

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn independent_eye_outputs_pin_camera_and_predictor_across_a_failed_retirement() {
    use crate::{
        eye_processing::{EyeBypass, EyeProcessor, HostedPrediction, IMAGE_BYTES},
        file_callback_frames::{read_eye_snapshot, HostedRead},
    };
    use sranipal_core::{eye::Version, gaze::VERBOSE_BYTES};
    use std::sync::Arc;

    let root = Dir::new();
    let mut writer = EyePublisher::new(&root.0).unwrap();
    writer.enable_hosted().unwrap();
    let assets = crate::model_test_assets::root();
    let mut model = EyeProcessor::load(&assets).unwrap();
    let mut verbose = [0; VERBOSE_BYTES];
    verbose[0] = 9;
    verbose[36..40].copy_from_slice(&0.125f32.to_le_bytes());
    let frame = model
        .process(&verbose, 52, 104, None, EyeBypass::default())
        .unwrap();
    let now = crate::monotonic_ns().unwrap() - 100;
    writer.publish(&frame, now).unwrap();
    let rootpath = &root.0;
    let empty = read_eye_snapshot(rootpath).unwrap().unwrap();
    let token = HostedRead {
        generation: 99,
        initialized_ns: now,
    };
    assert!(empty.hosted_capable());
    assert!(empty.module_output(14, token).is_none());

    let entry = HostedPrediction {
        version: Version::V2,
        generation: 99,
        sequence: 49,
        timestamp: 98,
        verbose: [0; VERBOSE_BYTES],
        image: Arc::from(vec![71; IMAGE_BYTES]),
        values: [0.875; 30],
        mode: None,
    };
    writer
        .set_hosted_prediction(Version::V2, Some(&entry), now + 1)
        .unwrap();
    let pinned = read_eye_snapshot(rootpath).unwrap().unwrap();
    let fields = |view: &crate::file_callback_frames::EyeSnapshot, kind, fields: &[u16]| {
        view.fields(kind, fields).unwrap()
    };
    assert_eq!(fields(&pinned, 11, &[1]), [52i32.to_le_bytes()]);
    let old = pinned.module_output(14, token).unwrap();
    assert_eq!(fields(&old, 14, &[2]), [49i32.to_le_bytes()]);
    assert_eq!(fields(&old, 14, &[1])[0], vec![71; IMAGE_BYTES]);
    assert!(pinned.module_output(12, token).is_none());
    assert!(pinned
        .module_output(
            14,
            HostedRead {
                generation: 100,
                ..token
            }
        )
        .is_none());
    assert!(pinned
        .module_output(
            14,
            HostedRead {
                initialized_ns: now + 2,
                ..token
            }
        )
        .is_none());

    // Fail the atomic rename. The published output and the retryable producer
    // state must still refer to the old publication once the path is restored.
    let path = rootpath.join("eye-modules.frame");
    let saved = rootpath.join("saved");
    fs::rename(&path, &saved).unwrap();
    fs::create_dir(&path).unwrap();
    assert!(writer
        .set_hosted_prediction(Version::V2, None, now + 2)
        .is_err());
    fs::remove_dir(&path).unwrap();
    fs::rename(&saved, &path).unwrap();
    assert!(read_eye_snapshot(rootpath)
        .unwrap()
        .unwrap()
        .module_output(14, token)
        .is_some());
    writer
        .set_hosted_prediction(Version::V2, None, now + 3)
        .unwrap();
    assert!(read_eye_snapshot(rootpath)
        .unwrap()
        .unwrap()
        .module_output(14, token)
        .is_none());
    assert!(pinned.module_output(14, token).is_some());
    writer.close().unwrap();
    assert!(!path.exists());
}

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn quiet_hosted_camera_keeps_its_own_frame_until_retirement_or_owner_exit() {
    use crate::{
        eye_processing::{self, EyeBypass, EyeProcessor, HostedCamera, IMAGE_BYTES},
        file_callback_frames::{family_ready, read_eye_snapshot, FileCallbackCursor, HostedRead},
    };
    use sranipal_core::gaze::VERBOSE_BYTES;
    use std::sync::Arc;

    let assets = crate::model_test_assets::root();
    let mut model = EyeProcessor::load(&assets).unwrap();
    for stereo in [false, true] {
        let root = Dir::new();
        let mut publisher = EyePublisher::new(&root.0).unwrap();
        publisher.enable_hosted().unwrap();
        let verbose = [0; VERBOSE_BYTES];
        let mut continuous = if stereo {
            model
                .process(&verbose, 31, 310, None, EyeBypass::default())
                .unwrap()
        } else {
            eye_processing::wearable(&verbose, 31, 310).unwrap()
        };
        let time = crate::monotonic_ns().unwrap() - 2_000_000_000;
        let token = HostedRead {
            generation: 7,
            initialized_ns: time,
        };
        let read = || read_eye_snapshot(&root.0).unwrap().unwrap();
        publisher.publish(&continuous, time).unwrap();
        assert!(family_ready(&root.0, 11));
        assert!(read().module_output(11, token).is_none());
        let mut hosted_verbose = verbose;
        hosted_verbose[0] = 8;
        hosted_verbose[36..40].copy_from_slice(&0.625f32.to_le_bytes());
        continuous.module_camera = Some(HostedCamera {
            generation: 7,
            sequence: 29,
            timestamp: 290,
            verbose: hosted_verbose,
            image: stereo.then(|| Arc::from(vec![96; IMAGE_BYTES])),
        });
        publisher.publish(&continuous, time + 1).unwrap();
        continuous.module_camera = None;
        publisher.publish(&continuous, time + 2).unwrap();
        let pinned = read();
        let camera = pinned.module_output(11, token).unwrap();
        assert!(camera.fresh());
        assert!(pinned
            .module_output(
                11,
                HostedRead {
                    generation: 8,
                    ..token
                }
            )
            .is_none());
        let fields = camera.fields(11, &[1, 2, 3]).unwrap();
        assert_eq!(fields[0], 29i32.to_le_bytes());
        assert_eq!(fields[1], 290i32.to_le_bytes());
        assert_eq!(fields[2], hosted_verbose);
        assert_eq!(
            camera.fields(11, &[0]).map(|f| f[0].clone()),
            stereo.then(|| vec![96; IMAGE_BYTES])
        );
        let data = fs::read(root.0.join("eye.frame")).unwrap();
        assert_eq!(data[28..32], 31i32.to_le_bytes());

        let mut cursor = FileCallbackCursor::new(root.0.clone(), 11, &[]).unwrap();
        cursor.set_module_generation(move || Some(token));
        assert!(cursor.prepare().unwrap().is_some());
        cursor.accept();
        publisher.publish(&continuous, time + 3).unwrap();
        assert!(cursor.prepare().unwrap().is_none());

        publisher.clear_hosted_camera().unwrap();
        assert!(read().module_output(11, token).is_none());
        assert!(pinned.module_output(11, token).is_some());
        // Leave both exact inodes at their normal paths, as after a killed process.
        for name in ["eye.frame", "eye-modules.frame"] {
            fs::hard_link(root.0.join(name), root.0.join(format!("{name}.orphan"))).unwrap();
        }
        publisher.close().unwrap();
        for name in ["eye.frame", "eye-modules.frame"] {
            fs::rename(root.0.join(format!("{name}.orphan")), root.0.join(name)).unwrap();
        }
        assert!(!family_ready(&root.0, 11));
        assert!(read_eye_snapshot(&root.0).unwrap().is_none());
        assert!(!pinned.fresh());
    }
}
