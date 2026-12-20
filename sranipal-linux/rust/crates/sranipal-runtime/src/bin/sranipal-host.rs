//! Standalone loopback SDK host for independently running frame producers.
mod common;
#[path = "sranipal-host/producers.rs"]
mod producers;

use sranipal_runtime::{publication::default_directory, sdk_host::SdkHost};
use std::{
    collections::HashSet,
    env,
    error::Error,
    ffi::OsString,
    io::{self, Write},
    path::PathBuf,
    process::ExitCode,
    time::{Duration, Instant},
};

const HELP: &str = "\
sranipal-host [--frame-dir DIR] [--master-port PORT] [--alive-port PORT]
              [--live [--eye-images] --assets DIR | --eye-replay FILE --facial-replay FILE --assets DIR]

Serve eye and facial SDK frame files over loopback. The JSON startup line
reports master_port and alive_port. Ctrl+C stops the host and its subscribers.

  --frame-dir DIR      Directory shared with eye and facial producers
                       (default SRANIPAL_LINUX_FRAME_DIR or XDG_RUNTIME_DIR/sranipal-linux)
  --master-port PORT   SDK request port (0 selects an available port)
  --alive-port PORT    SDK liveness port (0 selects an available port)
  --live               Start native eye and facial capture with reconnect
  --eye-images         Request stereo images for camera-based eyelids during live capture
  --eye-replay FILE    Timed eye recording, paired with --facial-replay
  --facial-replay FILE Facial capture recording, played at 32 frames/s
  --assets DIR         Original model data directory for the native producers

With no producer option, the host only serves externally published frames.
Owned producers report on stderr. The startup JSON includes both PIDs, and
the final JSON reports both exit codes. Replay ends after both streams finish.";

struct Args {
    directory: Option<PathBuf>,
    master: u16,
    alive: u16,
    mode: Option<producers::Mode>,
}

fn parse(mut args: impl Iterator<Item = OsString>) -> Result<Option<Args>, Box<dyn Error>> {
    let mut config = Args {
        directory: None,
        master: 0,
        alive: 0,
        mode: None,
    };
    let (mut assets, mut eye, mut facial, mut live) = (None, None, None, false);
    let mut eye_images = false;
    let mut seen = HashSet::new();
    while let Some(arg) = args.next() {
        if !seen.insert(arg.clone()) {
            return Err(format!("duplicate option {}", arg.to_string_lossy()).into());
        }
        match arg.to_str() {
            Some("-h" | "--help") => return Ok(None),
            Some("--live") => live = true,
            Some("--eye-images") => eye_images = true,
            Some("--frame-dir" | "--assets" | "--eye-replay" | "--facial-replay") => {
                let path = args
                    .next()
                    .filter(|p| !p.is_empty() && !p.as_encoded_bytes().starts_with(b"--"))
                    .ok_or_else(|| format!("{} requires a path", arg.to_string_lossy()))?;
                let field = match arg.to_str() {
                    Some("--frame-dir") => &mut config.directory,
                    Some("--assets") => &mut assets,
                    Some("--eye-replay") => &mut eye,
                    _ => &mut facial,
                };
                *field = Some(PathBuf::from(path));
            }
            Some("--master-port" | "--alive-port") => {
                let value = args.next().ok_or("missing port number")?;
                let port = value.to_str().ok_or("expected port 0..65535")?.parse()?;
                if arg == "--master-port" {
                    config.master = port;
                } else {
                    config.alive = port;
                }
            }
            _ => return Err(format!("unknown option {}", arg.to_string_lossy()).into()),
        }
    }
    if eye_images && !live {
        return Err("--eye-images requires --live".into());
    }
    config.mode =
        match (live, eye, facial, assets) {
            (false, None, None, None) => None,
            (true, None, None, Some(assets)) => Some(producers::Mode::Live { assets, eye_images }),
            (false, Some(eye), Some(facial), Some(assets)) => Some(producers::Mode::Replay {
                assets,
                eye,
                facial,
            }),
            _ => return Err(
                "use --live --assets DIR or --eye-replay FILE --facial-replay FILE --assets DIR"
                    .into(),
            ),
        };
    Ok(Some(config))
}

fn report(value: serde_json::Value) -> io::Result<()> {
    let mut out = io::stdout().lock();
    writeln!(out, "{value}")?;
    out.flush()
}

fn run() -> Result<(), Box<dyn Error>> {
    let Some(args) = parse(env::args_os().skip(1))? else {
        println!("{HELP}");
        return Ok(());
    };
    let root = match args.directory {
        Some(root) => root,
        None => default_directory()?,
    };
    let _signals = common::Signals::install()?;
    let plan = if let Some(mode) = args.mode {
        let exe = env::current_exe()?;
        Some(producers::Plan::prepare(
            mode,
            &root,
            exe.parent().ok_or("missing binary directory")?,
        )?)
    } else {
        None
    };
    let mut host = SdkHost::start_desktop(&root, args.master, args.alive)?;
    if host.desktop_eye_enabled_at_start() == Some(false) {
        eprintln!("Eye tracking is disabled. Run sranipal-linux-dashboard and select \"Use eye tracking\".");
    }
    let (master_port, alive_port) = host.ports();
    let mut trackers = match plan.map(producers::Plan::start).transpose() {
        Err(error) if error.kind() == io::ErrorKind::Interrupted && common::stopped(None) => {
            host.shutdown()?;
            return Ok(());
        }
        result => result?,
    };
    let mut started = serde_json::json!({ "master_port": master_port, "alive_port": alive_port });
    if let Some(children) = &trackers {
        started["producer_pids"] = children.pids();
    }
    report(started)?;
    while !common::stopped(None) && host.running() {
        if let Some(children) = &mut trackers {
            if !children.running()? {
                break;
            }
        }
        common::waiting(Instant::now() + Duration::from_millis(50), None);
    }
    if let Some(children) = &mut trackers {
        children.shutdown()?;
    }
    host.shutdown()?;
    if let Some(children) = &trackers {
        report(serde_json::json!({ "producer_exits": children.exits() }))?;
        if children.failed() {
            return Err("one or more trackers failed".into());
        }
    }
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("SDK host failed: {error}");
            ExitCode::FAILURE
        }
    }
}
