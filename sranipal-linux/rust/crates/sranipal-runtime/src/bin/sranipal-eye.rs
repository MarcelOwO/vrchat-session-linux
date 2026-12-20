//! Standalone native eye producer for the Vive Pro Eye.
#[allow(dead_code)]
mod common;
#[path = "sranipal-eye/options.rs"]
mod options;
use common::{stopped, Signals};
use sranipal_runtime::{eye_supervisor::supervise, monotonic_ns, Result};
use std::{io, process::ExitCode};

const HELP: &str = "\
sranipal-eye --live [options]

Publish SRanipal v1 and v2 eye frames from a Vive Pro Eye USB tracker.
Press Ctrl+C for acknowledged shutdown.

  --duration SECONDS        Maximum time including startup (default continuous)
  --device-wait SECONDS     Wait for enumeration and device access on each connection
  --wake-on-discovery       Start the HTC status keepalive during --device-wait
  --reconnect-after-streaming  Learn the first streaming unit and retry on disconnect
  --reconnect               Retry with an explicit port or hub and expected unit serial
  --reconnect-interval SEC  Delay between retries (default 1 second)
  --reconnect-attempts N    Retry limit (default 0, unlimited)
  --frame-dir DIR           SDK files (default SRANIPAL_LINUX_FRAME_DIR, then XDG_RUNTIME_DIR/sranipal-linux)
  --eye-images              Request stereo images for camera-based eyelids
  --assets DIR              Model asset root for --eye-images
  --sysfs-name PORT         Select the exact eye USB port, for example 2-3.4
  --hub PORT                Restrict eye USB and HTC status HID discovery to this hub
  --expected-unit-serial S  Require the negotiated eye tracker to report this serial
  --restore-calibration     Restore this tracker's saved calibration before gaze
  --calibration-api         Serve calibration commands on this eye connection
  --calibration-no-local-profile  Skip profile save and stop-time restore with --calibration-api
  --time-sync-attempts N    Attempts per SDK clock request (1 to 999, default 1)
  --ignore-saved-frequency  Skip the usual per-tracker gaze-rate restore
  --help                    Show this help

By default, eyelids use the wearable gaze stream. Camera-based eyelids need
the eye model and a tracker that accepts the image subscription.";

fn run() -> Result<ExitCode> {
    let Some(config) = options::parse(std::env::args_os().skip(1), monotonic_ns()?)? else {
        println!("{HELP}");
        return Ok(ExitCode::SUCCESS);
    };
    let _signals = Signals::install()?;
    let result = supervise(
        config.generation,
        config.recovery,
        &mut monotonic_ns,
        &mut || stopped(None),
        std::thread::sleep,
        |generation, bound, output, now, stop| {
            config.connection.run(generation, bound, output, now, stop)
        },
    );
    serde_json::to_writer_pretty(io::stdout().lock(), &result).map_err(io::Error::other)?;
    println!();
    Ok(if result.error.is_some() {
        ExitCode::FAILURE
    } else {
        ExitCode::SUCCESS
    })
}

fn main() -> ExitCode {
    run().unwrap_or_else(|error| {
        eprintln!("Eye tracking failed: {error}");
        ExitCode::FAILURE
    })
}
