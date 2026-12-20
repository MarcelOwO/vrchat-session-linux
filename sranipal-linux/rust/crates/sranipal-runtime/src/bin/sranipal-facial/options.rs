use sranipal_runtime::{
    facial::{Timestamp, Versions},
    publication::default_directory,
    Error, Result,
};
use std::{path::PathBuf, time::Duration};
#[derive(Clone, Copy)]
pub(super) enum Packing {
    Native,
    Swapped,
    Query,
}
pub(super) struct Options {
    pub(super) live: bool,
    pub(super) replay: Option<PathBuf>,
    pub(super) assets: PathBuf,
    pub(super) output: PathBuf,
    pub(super) versions: Versions,
    pub(super) packing: Packing,
    pub(super) sensor: u32,
    pub(super) preview: bool,
    pub(super) diagnostics: bool,
    pub(super) timestamp: Timestamp,
    pub(super) duration: Option<Duration>,
    pub(super) timeout: f64,
    pub(super) node: Option<String>,
    pub(super) reconnect: Option<u32>,
    pub(super) require_fresh: bool,
    pub(super) camera_id: Option<String>,
    pub(super) usb_id: Option<String>,
    pub(super) device_wait: Duration,
    pub(super) wait_for_first_camera: bool,
    pub(super) hosted_input: bool,
    pub(super) retry: Duration,
    pub(super) replay_interval: Option<Duration>,
    pub(super) hold: Duration,
}
pub(super) const HELP: &str = "\
sranipal-facial --assets DIR (--live | --replay FILE) [options]

Output options
  --frame-dir DIR            SDK output directory, defaults to the Linux runtime directory
  --version 1|2|both         SDK lip versions, default both
  --timestamp host|device    Signed SDK milliseconds, default host capture time
  --no-preview               Omit packed images from SDK frame files
  --diagnostics              Enable sranipal-linux-status --module face
  --hosted-input             Send images and model outputs to the local ViveSR host
  --require-fresh-output     Exit 2 unless the last SDK frame is fresh at the end
  --duration SECONDS         Limit run time
  --packing MODE             native, swap-halves or query-uvc (live only for query)

Live camera options
  --device /dev/videoN       Otherwise choose a matching streaming node automatically
  --usb-id VVVV:PPPP         Restrict discovery to this USB vendor and product
  --camera-id SHA256         Restrict selection to the preflight camera identity
  --device-wait SECONDS      Wait for initial discovery, default one scan
  --wait-for-first-camera    Keep waiting while the matching camera is absent, subject to --duration
  --configure-facial-sensor  Configure the facial camera and query its packing by default
  --enable-facial-stream     Only switch the facial stream on and off
  --timeout SECONDS          Frame wait timeout, default 1
  --reconnect                Retry the original physical camera on disconnect
  --reconnect-attempts N     Limit retries per disconnect, zero means unlimited with --reconnect
  --retry-interval SECONDS   Delay between attempts, default 1

Offline replay options
  --replay-fps FPS           Pace generated frames, default unpaced
  --hold-last-ms N           Keep the final file for a reader, up to 5000 milliseconds

Ctrl+C or SIGTERM closes capture and releases the output files.
";
fn number(s: &str) -> Result<f64> {
    let v = s
        .parse::<f64>()
        .map_err(|_| Error::Invalid("invalid number"))?;
    if !v.is_finite() || !(0.000001..=86400.).contains(&v) {
        return Err(Error::Invalid(
            "number must be finite and in [0.000001,86400]",
        ));
    }
    Ok(v)
}
pub(super) fn parse(args: impl Iterator<Item = String>) -> Result<Option<Options>> {
    let mut args = args.peekable();
    let mut live = false;
    let mut replay = None;
    let mut assets = None;
    let mut output = None;
    let mut versions = Versions::Both;
    let mut packing = None;
    let mut sensor = 0;
    let mut preview = true;
    let mut diagnostics = false;
    let mut timestamp = Timestamp::Host;
    let mut duration = None;
    let mut timeout = 1.;
    let mut node = None;
    let mut reconnect = false;
    let mut attempts = 0;
    let mut device_wait = Duration::ZERO;
    let mut wait_for_first_camera = false;
    let mut usb_id = None;
    let mut camera_id = None;
    let mut require_fresh = false;
    let mut hosted_input = false;
    let mut retry = Duration::from_secs(1);
    let mut interval = None;
    let mut hold = Duration::ZERO;
    let mut live_flags = false;
    let mut replay_flags = false;
    let mut seen = std::collections::HashSet::new();
    while let Some(arg) = args.next() {
        if arg == "--help" || arg == "-h" {
            if !seen.is_empty() || args.peek().is_some() {
                return Err(Error::Invalid("--help must be used alone"));
            }
            return Ok(None);
        }
        if !seen.insert(arg.clone()) {
            return Err(Error::Invalid("duplicate option"));
        }
        let mut value = || args.next().ok_or(Error::Invalid("option requires a value"));
        match arg.as_str() {
            "--live" => live = true,
            "--replay" => replay = Some(PathBuf::from(value()?)),
            "--assets" => assets = Some(PathBuf::from(value()?)),
            "--frame-dir" => output = Some(PathBuf::from(value()?)),
            "--version" => {
                versions = match value()?.as_str() {
                    "1" => Versions::V1,
                    "2" => Versions::V2,
                    "both" => Versions::Both,
                    _ => return Err(Error::Invalid("invalid SDK version")),
                }
            }
            "--packing" => {
                packing = Some(match value()?.as_str() {
                    "native" => Packing::Native,
                    "swap-halves" => Packing::Swapped,
                    "query-uvc" => {
                        live_flags = true;
                        Packing::Query
                    }
                    _ => return Err(Error::Invalid("invalid packing")),
                })
            }
            "--timestamp" => {
                timestamp = match value()?.as_str() {
                    "host" => Timestamp::Host,
                    "device" => Timestamp::Device,
                    _ => return Err(Error::Invalid("invalid timestamp source")),
                }
            }
            "--no-preview" => preview = false,
            "--diagnostics" => diagnostics = true,
            "--duration" => duration = Some(Duration::from_secs_f64(number(&value()?)?)),
            "--configure-facial-sensor" => {
                live_flags = true;
                sensor |= 1;
            }
            "--enable-facial-stream" => {
                live_flags = true;
                sensor |= 2;
            }
            "--hosted-input" => hosted_input = true,
            "--require-fresh-output" => require_fresh = true,
            "--camera-id" => {
                live_flags = true;
                let id = value()?.to_ascii_lowercase();
                if id.len() != 64 || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
                    return Err(Error::Invalid("expected 64 hex digits for camera id"));
                }
                camera_id = Some(id);
            }
            "--usb-id" => {
                live_flags = true;
                let id = value()?.to_ascii_lowercase();
                if id.len() != 9
                    || id.as_bytes()[4] != b':'
                    || !id
                        .bytes()
                        .enumerate()
                        .all(|(i, b)| i == 4 || b.is_ascii_hexdigit())
                {
                    return Err(Error::Invalid("expected USB id VVVV:PPPP"));
                }
                usb_id = Some(id);
            }
            "--wait-for-first-camera" => {
                live_flags = true;
                wait_for_first_camera = true;
            }
            "--device-wait" => {
                live_flags = true;
                device_wait = Duration::from_secs_f64(number(&value()?)?);
            }
            "--reconnect" => {
                live_flags = true;
                reconnect = true;
            }
            "--device" => {
                live_flags = true;
                node = Some(value()?);
            }
            "--timeout" => {
                live_flags = true;
                timeout = number(&value()?)?;
            }
            "--reconnect-attempts" => {
                live_flags = true;
                attempts = value()?
                    .parse::<u32>()
                    .map_err(|_| Error::Invalid("invalid retry count"))?;
                if attempts > 10000 {
                    return Err(Error::Invalid("too many retries"));
                }
            }
            "--retry-interval" => {
                live_flags = true;
                let n = number(&value()?)?;
                if n > 60. {
                    return Err(Error::Invalid("retry interval exceeds 60s"));
                }
                retry = Duration::from_secs_f64(n);
            }
            "--replay-fps" => {
                replay_flags = true;
                let fps = number(&value()?)?;
                if !(0.1..=1000.).contains(&fps) {
                    return Err(Error::Invalid("replay fps must be in [0.1,1000]"));
                }
                interval = Some(Duration::from_secs_f64(1. / fps));
            }
            "--hold-last-ms" => {
                replay_flags = true;
                let n = value()?
                    .parse::<u64>()
                    .map_err(|_| Error::Invalid("invalid hold time"))?;
                if n > 5000 {
                    return Err(Error::Invalid("hold time exceeds 5000ms"));
                }
                hold = Duration::from_millis(n);
            }
            _ => return Err(Error::Invalid("unknown option (use --help)")),
        }
    }
    if live == replay.is_some() {
        return Err(Error::Invalid("select exactly one of --live or --replay"));
    }
    if live && replay_flags || !live && live_flags {
        return Err(Error::Invalid("live and replay options cannot be combined"));
    }
    if sensor == 3 {
        return Err(Error::Invalid("select configure or enable-only, not both"));
    }
    let packing = packing.unwrap_or(if sensor == 1 {
        Packing::Query
    } else {
        Packing::Native
    });
    if wait_for_first_camera
        && node.as_deref().is_some_and(|name: &str| {
            !name
                .strip_prefix("/dev/video")
                .is_some_and(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
        })
    {
        return Err(Error::Invalid("expected a /dev/videoN camera node"));
    }
    let assets = assets.ok_or(Error::Invalid("--assets is required"))?;
    let output = match output {
        Some(p) => p,
        None => default_directory()?,
    };
    Ok(Some(Options {
        live,
        replay,
        assets,
        output,
        versions,
        packing,
        sensor,
        preview,
        diagnostics,
        timestamp,
        duration,
        timeout,
        node,
        reconnect: (reconnect || attempts > 0).then_some(attempts),
        require_fresh,
        camera_id,
        usb_id,
        device_wait,
        wait_for_first_camera,
        hosted_input,
        retry,
        replay_interval: interval,
        hold,
    }))
}
