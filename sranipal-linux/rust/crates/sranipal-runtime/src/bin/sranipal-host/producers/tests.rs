use super::*;
use std::{
    os::unix::fs::DirBuilderExt,
    sync::atomic::{AtomicUsize, Ordering},
};

struct Fixture(PathBuf);

impl Fixture {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let root = std::env::temp_dir().join(format!(
            "srl-trackers-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        let models = root.join("model/LPrediction");
        fs::create_dir_all(&models).unwrap();
        for ext in ["json", "params"] {
            fs::write(models.join(format!("lip_opencl.{ext}")), b"x").unwrap();
        }
        let fixture = Self(root);
        for binary in ["sranipal-eye", "sranipal-eye-replay", "sranipal-facial"] {
            fixture.script(binary, "exit 0");
        }
        fs::write(fixture.0.join("eye-capture"), b"SREYET02\x03").unwrap();
        let mut face = b"SRLREPL1".to_vec();
        face.extend(sranipal_runtime::replay::RECORD_BYTES.to_le_bytes());
        face.extend(1u32.to_le_bytes());
        fs::write(fixture.0.join("face-capture"), face).unwrap();
        fixture
    }
    fn script(&self, name: &str, lines: &str) {
        let file = self.0.join(name);
        fs::write(&file, format!("#!/bin/sh\n{lines}\n")).unwrap();
        fs::set_permissions(file, fs::Permissions::from_mode(0o700)).unwrap();
    }
    fn plan(&self, live: bool) -> Result<Plan, Box<dyn Error>> {
        let assets = self.0.clone();
        let mode = if live {
            Mode::Live {
                assets,
                eye_images: false,
            }
        } else {
            Mode::Replay {
                assets,
                eye: self.0.join("eye-capture"),
                facial: self.0.join("face-capture"),
            }
        };
        Plan::prepare(mode, &self.0, &self.0)
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn until(mut ready: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(3);
    while !ready() {
        assert!(Instant::now() < deadline, "tracker test deadline elapsed");
        thread::sleep(Duration::from_millis(5));
    }
}

#[test]
fn parser_preserves_host_only_default_and_requires_complete_owned_modes() {
    let parse = |args: &[&str]| super::super::parse(args.iter().map(Into::into));
    assert!(parse(&[]).unwrap().unwrap().mode.is_none());
    for invalid in [
        vec!["--assets", "."],
        vec!["--eye-images"],
        vec!["--eye-images", "--live"],
        vec![
            "--eye-images",
            "--eye-replay",
            "a",
            "--facial-replay",
            "b",
            "--assets",
            ".",
        ],
        vec!["--eye-replay", "a", "--assets", "."],
        vec!["--live", "--assets", ".", "--facial-replay", "a"],
        vec!["--live", "--live", "--assets", "."],
        vec!["--eye-replay", "--assets"],
    ] {
        assert!(parse(&invalid).is_err());
    }
    assert!(matches!(
        parse(&["--assets", ".", "--live"]).unwrap().unwrap().mode,
        Some(Mode::Live {
            eye_images: false,
            ..
        })
    ));
    assert!(matches!(
        parse(&["--assets", ".", "--eye-images", "--live"])
            .unwrap()
            .unwrap()
            .mode,
        Some(Mode::Live {
            eye_images: true,
            ..
        })
    ));
    assert!(matches!(
        parse(&["--eye-replay", "a", "--facial-replay", "b", "--assets", "."])
            .unwrap()
            .unwrap()
            .mode,
        Some(Mode::Replay { .. })
    ));
}

#[test]
fn plans_validate_inputs_and_supply_native_pacing_and_capture_flags() {
    let fixture = Fixture::new();
    let args = |cmd: &Command| {
        cmd.get_args()
            .map(|s| s.to_str().unwrap().to_owned())
            .collect::<Vec<_>>()
    };
    let replay = fixture.plan(false).unwrap();
    assert!(replay
        .eye
        .get_program()
        .to_string_lossy()
        .ends_with("/sranipal-eye-replay"));
    assert!(args(&replay.eye)
        .windows(2)
        .any(|args| args == ["--event-interval-ms", "30"]));
    assert!(args(&replay.facial)
        .windows(2)
        .any(|args| args == ["--replay-fps", "32"]));
    let live = fixture.plan(true).unwrap();
    assert!(args(&live.eye).contains(&"--wake-on-discovery".to_owned()));
    assert!(args(&live.eye).contains(&"--reconnect-after-streaming".to_owned()));
    assert!(args(&live.eye).contains(&"--calibration-api".to_owned()));
    assert!(args(&live.eye)
        .windows(2)
        .any(|pair| pair == ["--time-sync-attempts", "999"]));
    assert!(args(&live.facial).contains(&"--configure-facial-sensor".to_owned()));
    assert!(!args(&live.facial).contains(&"--hosted-input".to_owned()));
    fs::write(fixture.0.join("face-capture"), b"invalid").unwrap();
    assert!(fixture.plan(false).is_err());
    fs::remove_file(fixture.0.join("model/LPrediction/lip_opencl.params")).unwrap();
    assert!(fixture.plan(true).is_err());
}

#[test]
fn stereo_capture_validates_eye_assets_before_launch_and_passes_them_to_the_eye_child() {
    let fixture = Fixture::new();
    let live = || {
        Plan::prepare(
            Mode::Live {
                assets: fixture.0.clone(),
                eye_images: true,
            },
            &fixture.0,
            &fixture.0,
        )
    };
    let wearable = fixture.plan(true).unwrap();
    assert!(!wearable
        .eye
        .get_args()
        .any(|s| s == "--assets" || s == "--eye-images"));
    let model = fixture.0.join("model/EyePrediction");
    fs::create_dir(&model).unwrap();
    fs::write(model.join("00-0000.params_opencl.json"), b"x").unwrap();
    assert!(live().is_err());
    let weights = model.join("00-0000.params_opencl.params");
    fs::write(&weights, []).unwrap();
    assert!(live().is_err());
    fs::write(&weights, b"x").unwrap();
    let stereo = live().unwrap();
    let args: Vec<_> = stereo.eye.get_args().collect();
    assert!(args.contains(&std::ffi::OsStr::new("--eye-images")));
    assert!(args
        .windows(2)
        .any(|p| p[0] == "--assets" && p[1] == fixture.0));
    assert!(wearable.facial.get_args().eq(stereo.facial.get_args()));
}

#[test]
fn replay_waits_for_both_and_reports_every_exit_code() {
    let fixture = Fixture::new();
    fixture.script("sranipal-eye-replay", "exit 7");
    fixture.script("sranipal-facial", "exec /bin/sleep .2");
    let mut pair = fixture.plan(false).unwrap().start().unwrap();
    until(|| {
        pair.running().unwrap();
        pair.children[0].code.is_some()
    });
    assert!(pair.running().unwrap());
    assert_eq!(pair.exits()["eye"], 7);
    until(|| !pair.running().unwrap());
    assert_eq!(pair.exits(), serde_json::json!({"eye":7,"facial":0}));
    assert!(pair.failed());
}

#[test]
fn live_loss_leaves_the_other_stream_running_until_graceful_stop() {
    let fixture = Fixture::new();
    fixture.script("sranipal-facial", "exec /bin/sleep 20");
    let mut pair = fixture.plan(true).unwrap().start().unwrap();
    until(|| {
        pair.running().unwrap();
        pair.children[0].code.is_some()
    });
    assert!(pair.running().unwrap());
    assert!(pair.failed()); // A live source which unexpectedly returns zero has also stopped.
    pair.shutdown().unwrap();
    assert_eq!(
        pair.exits(),
        serde_json::json!({"eye":0,"facial":128+libc::SIGTERM})
    );
    assert!(!pair.running().unwrap());
}

#[test]
fn shutdown_reaps_even_a_stubborn_tracker_and_second_spawn_failure_rolls_back() {
    let fixture = Fixture::new();
    let ready = fixture.0.join("ready");
    fixture.script(
        "sranipal-eye-replay",
        &format!(
            "trap '' TERM\n: > '{}'\nexec /bin/sleep 20",
            ready.display()
        ),
    );
    fixture.script("sranipal-facial", "exec /bin/sleep 20");
    let mut pair = fixture.plan(false).unwrap().start().unwrap();
    let pids: Vec<_> = pair.children.iter().map(|p| p.child.id()).collect();
    until(|| ready.is_file());
    pair.stop_with_grace(Duration::from_millis(30)).unwrap();
    assert_eq!(pair.exits()["eye"], 128 + libc::SIGKILL);
    assert!(pair.failed());
    for pid in pids {
        assert!(!Path::new(&format!("/proc/{pid}")).exists());
    }

    fixture.script("sranipal-eye-replay", "exec /bin/sleep 20");
    let plan = fixture.plan(false).unwrap();
    fs::remove_file(fixture.0.join("sranipal-facial")).unwrap();
    let start = Instant::now();
    assert_eq!(plan.start().err().unwrap().kind(), io::ErrorKind::NotFound);
    assert!(start.elapsed() < Duration::from_secs(3));
}
