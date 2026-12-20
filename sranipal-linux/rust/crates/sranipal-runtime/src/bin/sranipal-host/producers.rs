//! Own the optional pair of capture processes for the standalone SDK host.
use sranipal_runtime::{
    eye_events::Association,
    eye_replay::{EyeReplay, Format},
    replay::Replay,
};
use std::{
    error::Error,
    fs::{self, File, OpenOptions},
    io,
    os::unix::{
        fs::{OpenOptionsExt, PermissionsExt},
        process::{CommandExt, ExitStatusExt},
    },
    path::{Path, PathBuf},
    process::{Child, Command, ExitStatus, Stdio},
    thread,
    time::{Duration, Instant},
};

pub(super) enum Mode {
    Live {
        assets: PathBuf,
        eye_images: bool,
    },
    Replay {
        assets: PathBuf,
        eye: PathBuf,
        facial: PathBuf,
    },
}

fn input_error(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message.into())
}

fn child_path(path: &Path) -> io::Result<PathBuf> {
    let full = std::path::absolute(path)?;
    if full.to_str().is_none() {
        return Err(input_error(format!(
            "tracker path must be UTF-8: {}",
            full.display()
        )));
    }
    Ok(full)
}

fn regular(path: &Path) -> io::Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK)
        .open(path)
        .map_err(|error| io::Error::new(error.kind(), format!("{}: {error}", path.display())))?;
    if !file.metadata()?.is_file() {
        return Err(input_error(format!(
            "expected a regular file: {}",
            path.display()
        )));
    }
    Ok(file)
}

fn model_files(assets: &Path, subdir: &str, stem: &str) -> io::Result<()> {
    let directory = assets.join("model").join(subdir);
    for extension in ["json", "params"] {
        let path = directory.join(format!("{stem}.{extension}"));
        if regular(&path)?.metadata()?.len() == 0 {
            return Err(input_error(format!(
                "empty model asset: {}",
                path.display()
            )));
        }
    }
    Ok(())
}

fn command(directory: &Path, name: &str) -> io::Result<Command> {
    let binary = directory.join(name);
    let metadata = fs::metadata(&binary)
        .map_err(|e| io::Error::new(e.kind(), format!("{}: {e}", binary.display())))?;
    if !metadata.is_file() || metadata.permissions().mode() & 0o111 == 0 {
        return Err(input_error(format!(
            "expected an executable tracker: {}",
            binary.display()
        )));
    }
    let mut cmd = Command::new(binary);
    cmd.stdin(Stdio::null())
        .stdout(Stdio::from(io::stderr()))
        .stderr(Stdio::inherit());
    // The supervisor forwards shutdown once. Each child receives SIGTERM even
    // if the supervisor is killed after fork, including during an active stream.
    let parent = unsafe { libc::getpid() };
    cmd.process_group(0);
    unsafe {
        cmd.pre_exec(move || {
            if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM) != 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::getppid() != parent {
                return Err(io::Error::from_raw_os_error(libc::EPIPE));
            }
            Ok(())
        });
    }
    Ok(cmd)
}

/// Validate both commands and their inputs before opening either tracker.
pub(super) struct Plan {
    eye: Command,
    facial: Command,
    live: bool,
}

impl Plan {
    pub(super) fn prepare(
        mode: Mode,
        root: &Path,
        siblings: &Path,
    ) -> Result<Self, Box<dyn Error>> {
        let root = child_path(root)?;
        let mut facial = command(siblings, "sranipal-facial")?;
        let (mut eye, assets, live) = match mode {
            Mode::Live { assets, eye_images } => {
                let assets = child_path(&assets)?;
                let mut eye = command(siblings, "sranipal-eye")?;
                eye.args([
                    "--live",
                    "--device-wait",
                    "10",
                    "--wake-on-discovery",
                    "--reconnect-after-streaming",
                    "--calibration-api",
                    "--time-sync-attempts",
                    "999",
                ]);
                if eye_images {
                    model_files(&assets, "EyePrediction", "00-0000.params_opencl")?;
                    eye.args(["--eye-images", "--assets"]).arg(&assets);
                }
                facial.args([
                    "--live",
                    "--usb-id",
                    "0bb4:0321",
                    "--device-wait",
                    "10",
                    "--configure-facial-sensor",
                    "--packing",
                    "query-uvc",
                    "--reconnect",
                ]);
                (eye, assets, true)
            }
            Mode::Replay {
                assets,
                eye,
                facial: face,
            } => {
                let assets = child_path(&assets)?;
                let eye_input = child_path(&eye)?;
                let face_input = child_path(&face)?;
                let mut eye = command(siblings, "sranipal-eye-replay")?;
                // The runtime atomically replaces these paths. A capture at
                // one of them would be lost before its producer opened it.
                for input in [&eye_input, &face_input] {
                    let capture = fs::canonicalize(input)?;
                    for name in [
                        "eye.ports",
                        "eye.frame",
                        "lip.frame",
                        "lip-v1.frame",
                        ".eye.lock",
                        ".lip.lock",
                        ".lip-v1.lock",
                    ] {
                        if fs::canonicalize(root.join(name)).ok().as_ref() == Some(&capture) {
                            return Err(input_error(format!(
                                "replay input overlaps SDK output: {}",
                                input.display()
                            ))
                            .into());
                        }
                    }
                }
                let recording = EyeReplay::open(&eye_input, Format::Timed, None, false)?;
                if recording.association != Association::WearableOnly {
                    model_files(&assets, "EyePrediction", "00-0000.params_opencl")?;
                }
                Replay::new(regular(&face_input)?)?;
                eye.arg("--input")
                    .arg(eye_input)
                    .arg("--assets")
                    .arg(&assets)
                    .args(["--event-interval-ms", "30"]);
                facial.arg("--replay").arg(face_input).args([
                    "--replay-fps",
                    "32",
                    "--packing",
                    "native",
                ]);
                (eye, assets, false)
            }
        };
        model_files(&assets, "LPrediction", "lip_opencl")?;
        eye.arg("--frame-dir").arg(&root);
        facial
            .arg("--frame-dir")
            .arg(root)
            .arg("--assets")
            .arg(assets)
            .args(["--version", "both", "--timestamp", "host"]);
        Ok(Self { eye, facial, live })
    }

    pub(super) fn start(mut self) -> io::Result<Producers> {
        let mut processes = Producers {
            children: Vec::with_capacity(2),
            failed: false,
            live: self.live,
        };
        for (name, cmd) in [("eye", &mut self.eye), ("facial", &mut self.facial)] {
            if super::common::stopped(None) {
                return Err(io::ErrorKind::Interrupted.into());
            }
            let child = cmd.spawn().map_err(|e| {
                io::Error::new(e.kind(), format!("could not start {name} tracker: {e}"))
            })?;
            processes.children.push(Tracker {
                name,
                child,
                code: None,
                stopping: false,
            });
        }
        Ok(processes)
    }
}

struct Tracker {
    name: &'static str,
    child: Child,
    code: Option<i32>,
    stopping: bool,
}

pub(super) struct Producers {
    children: Vec<Tracker>,
    failed: bool,
    live: bool,
}

impl Producers {
    pub(super) fn pids(&self) -> serde_json::Value {
        self.children
            .iter()
            .map(|p| (p.name.to_owned(), serde_json::json!(p.child.id())))
            .collect()
    }

    pub(super) fn exits(&self) -> serde_json::Value {
        self.children
            .iter()
            .map(|p| (p.name.to_owned(), serde_json::json!(p.code)))
            .collect()
    }

    pub(super) fn failed(&self) -> bool {
        self.failed
    }

    fn record(live: bool, p: &mut Tracker, status: ExitStatus) -> bool {
        let code = status
            .code()
            .unwrap_or_else(|| 128 + status.signal().unwrap_or(0));
        p.code = Some(code);
        let failed = if p.stopping {
            !status.success() && !matches!(status.signal(), Some(libc::SIGTERM | libc::SIGINT))
        } else {
            live || !status.success()
        };
        if failed {
            eprintln!("{} tracker exited with {status}", p.name);
        }
        failed
    }

    pub(super) fn running(&mut self) -> io::Result<bool> {
        for p in &mut self.children {
            if p.code.is_none() {
                if let Some(status) = p.child.try_wait()? {
                    self.failed |= Self::record(self.live, p, status);
                }
            }
        }
        Ok(self.children.iter().any(|p| p.code.is_none()))
    }

    pub(super) fn shutdown(&mut self) -> io::Result<()> {
        self.stop_with_grace(Duration::from_secs(10))
    }

    fn stop_with_grace(&mut self, grace: Duration) -> io::Result<()> {
        if !self.running()? {
            return Ok(());
        }
        for p in &mut self.children {
            if p.code.is_none() && !p.stopping {
                p.stopping = true;
                // An unreaped child PID cannot be reused. SIGTERM triggers the
                // producers' normal shutdown, releasing device and file leases.
                if unsafe { libc::kill(p.child.id() as i32, libc::SIGTERM) } != 0 {
                    let error = io::Error::last_os_error();
                    if error.raw_os_error() != Some(libc::ESRCH) {
                        return Err(error);
                    }
                }
            }
        }
        let deadline = Instant::now() + grace;
        while self.running()? {
            if Instant::now() >= deadline {
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
        for p in &mut self.children {
            if p.code.is_none() {
                eprintln!("{} tracker exceeded its shutdown deadline", p.name);
                p.child.kill()?;
                let status = p.child.wait()?;
                Self::record(self.live, p, status);
                self.failed = true;
            }
        }
        Ok(())
    }
}

impl Drop for Producers {
    fn drop(&mut self) {
        // Also covers a failed second spawn, output errors and unwinding.
        if self.shutdown().is_err() {
            for p in &mut self.children {
                if p.code.is_none() {
                    let _ = p.child.kill();
                    let _ = p.child.wait();
                }
            }
        }
    }
}

#[cfg(test)]
#[path = "producers/tests.rs"]
mod tests;
