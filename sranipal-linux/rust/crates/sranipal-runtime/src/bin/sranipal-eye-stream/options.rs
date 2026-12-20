use super::invalid;
use sranipal_core::wire::Mode;
use sranipal_runtime::eye_device::setting_directory;
use sranipal_runtime::{
    eye_events::{ArrivalLimit, Association},
    eye_processing::EyeBypass,
    eye_startup::CalibrationPolicy,
    eye_stream::StreamConfig,
    Result,
};
use std::{collections::HashSet, num::NonZeroU32, path::PathBuf, time::Duration};

pub(super) const HELP: &str = "\
sranipal-eye-stream --frame-dir DIR --channel 0..11 [options]

Drive the Rust eye runtime with simulated platform USB on stdin using JSON lines.
By default the trace begins with an established stream. With --startup-wearable
it begins with an open platform channel. It never opens a USB or HID device.

  --association POLICY      htc-buffer (default), wearable-only, latest-image, matching-frame-id
  --assets DIR              Bundled model directory for image modes
  --sync-interval-ms MS     Periodic clock interval (default 1000)
  --max-clock-age-ms MS     Maximum age of the selected wearable clock offset
  --max-image-age-ms MS     Maximum age of either eye in latest-image mode
  --max-match-age-ms MS     Maximum age of matched inputs in matching-frame-id mode
  --allow-partial-measurements
  --legacy-bypass           Use measured eyelids for the legacy predictor
  --v2-bypass               Use measured eyelids for the v2 predictor
  --subscribed-streams IDS  Previously accepted streams in order, e.g. 0x505,0x50b
  --startup-wearable        Negotiate and subscribe gaze, selecting wearable-only association
  --startup-calibration MODE  off (default), saved-profile, or reference
                            saved-profile preserves the tracker if no local profile ID is saved
                            reference clears a differing device profile when the local ID is zero
  --calibration-dir DIR     Per-serial JSON archive directory for native startup
                            (default: sranipal-linux/calibration under XDG_STATE_HOME or ~/.local/state)
  --restore-frequency       Restore the identified tracker's saved advanced gaze rate
  --frequency-dir DIR       Override its per-user sranipal-linux/frequency directory
  --discover-stream-types   Read the stream catalogue during native startup
  --expected-unit-serial S  Require the unit identified during native startup to match
  --wearable-fields IDS     Field selection for gaze, comma-separated decimal or hex IDs
  --startup-timeout-ms MS   Total native startup budget (default 30000)
  --next-request-id ID      Simulated established broker's next nonzero u32 ID (default 1)
  --request-timeout-ms MS   Per-request reply timeout at startup and shutdown (default 30000)
  --shutdown-timeout-ms MS  Total time budget for orderly shutdown (default 3000)

Each turn supplies now_us, optional deadline_us (defaults to 250 ms later),
optional sample [host_before_us, device_us, host_after_us], and optional
usb_hex containing one bulk fragment of at most 16384 bytes. A due clock read
without a sample times out. Queued USB input survives a clock-only turn.
An optional gaze_sensitivity (0..1) sets the camera property before the turn.
Each stdout line acknowledges the turn and reports the published sequences,
control message headers and clock counters. {\"disconnect\":true} simulates
transport loss. EOF verifies that all USB fragments form complete messages.
For --startup-wearable the first turn supplies now_us; later turns supply USB
replies or advance time. Output includes the pending request, platform writes
in hex, decoded metadata, calibration outcome, unconfirmed writes and event headers. A sample on the final subscription
ACK processes its buffered events immediately; otherwise the next streaming
turn samples the clock. A required access grant ends the trace with access_required.
With negotiated subscriptions, send a turn with stop=true to start shutdown.
Then send USB replies or time-only turns. Shutdown reports waiting, closed
or failed and the exact platform writes in hex. EOF before the final reply
fails the trace. To inject a write failure, set write_error to short or
disconnected on the writing turn. channel_close_error=true fails channel close.
Use a private frame directory. EOF, errors and termination release eye.frame.
";

pub(super) struct Options {
    pub(super) root: PathBuf,
    pub(super) assets: Option<PathBuf>,
    pub(super) config: StreamConfig,
    pub(super) sync_seconds: f64,
    pub(super) streams: Option<Vec<u32>>,
    pub(super) next_id: NonZeroU32,
    pub(super) request_timeout: f64,
    pub(super) shutdown_timeout: Duration,
    pub(super) startup_wearable: bool,
    pub(super) calibration: CalibrationPolicy,
    pub(super) frequency_dir: Option<PathBuf>,
    pub(super) discover_streams: bool,
    pub(super) expected_serial: Option<String>,
    pub(super) wearable_fields: Vec<u32>,
    pub(super) startup_timeout: Duration,
}

fn ids(value: &str) -> Result<Vec<u32>> {
    value
        .split(',')
        .map(|id| {
            let result = if let Some(hex) = id.strip_prefix("0x") {
                u32::from_str_radix(hex, 16)
            } else {
                id.parse()
            };
            result.map_err(|_| invalid("expected comma-separated unsigned integer IDs"))
        })
        .collect()
}

fn seconds(ms: &str) -> Result<f64> {
    let value = ms
        .parse::<f64>()
        .map_err(|_| invalid("invalid milliseconds"))?
        / 1000.;
    if value.is_finite() && value > 0. {
        Ok(value)
    } else {
        Err(invalid("milliseconds must be finite and positive"))
    }
}

fn duration(ms: &str) -> Result<Duration> {
    let value = Duration::try_from_secs_f64(seconds(ms)?)
        .map_err(|_| invalid("time budget is out of range"))?;
    if value.is_zero() {
        return Err(invalid("time budget rounds to zero"));
    }
    Ok(value)
}

pub(super) fn parse(mut args: impl Iterator<Item = String>) -> Result<Option<Options>> {
    let mut root = None;
    let mut assets = None;
    let mut channel = None;
    let mut association = Association::HtcBuffer;
    let mut max_clock_age = None;
    let mut arrival_limit = None;
    let mut sync_seconds = 1.;
    let mut active = None;
    let mut next_id = NonZeroU32::MIN;
    let mut request_timeout = 30.;
    let mut shutdown_timeout = Duration::from_secs(3);
    let mut startup_timeout = Duration::from_secs(30);
    let mut startup_wearable = false;
    let mut calibration_mode = "off".to_owned();
    let mut calibration_dir = None;
    let mut restore_frequency = false;
    let mut frequency_dir = None;
    let mut discover_streams = false;
    let mut expected_serial = None;
    let mut wearable_fields = Vec::new();
    let mut allow_partial = false;
    let mut bypass = EyeBypass::default();
    let mut seen = HashSet::new();
    while let Some(arg) = args.next() {
        if !seen.insert(arg.clone()) {
            return Err(invalid(format!("duplicate option {arg}")));
        }
        if arg == "--help" || arg == "-h" {
            if seen.len() == 1 && args.next().is_none() {
                return Ok(None);
            }
            return Err(invalid("--help must be used alone"));
        }
        let mut value = || {
            args.next()
                .filter(|v| !v.starts_with("--"))
                .ok_or_else(|| invalid(format!("missing value for {arg}")))
        };
        match arg.as_str() {
            "--frame-dir" => root = Some(value()?.into()),
            "--assets" => assets = Some(value()?.into()),
            "--channel" => {
                channel = Some(
                    value()?
                        .parse::<u32>()
                        .ok()
                        .filter(|n| *n < 12)
                        .ok_or_else(|| invalid("channel must be in 0..11"))?,
                )
            }
            "--association" => association = Association::parse(&value()?)?,
            "--subscribed-streams" => active = Some(ids(&value()?)?),
            "--startup-wearable" => startup_wearable = true,
            "--startup-calibration" => calibration_mode = value()?,
            "--calibration-dir" => calibration_dir = Some(PathBuf::from(value()?)),
            "--restore-frequency" => restore_frequency = true,
            "--frequency-dir" => frequency_dir = Some(PathBuf::from(value()?)),
            "--discover-stream-types" => discover_streams = true,
            "--expected-unit-serial" => expected_serial = Some(value()?),
            "--wearable-fields" => wearable_fields = ids(&value()?)?,
            "--startup-timeout-ms" => startup_timeout = duration(&value()?)?,
            "--next-request-id" => {
                next_id = value()?
                    .parse()
                    .map_err(|_| invalid("next request ID must be a nonzero u32"))?;
            }
            "--request-timeout-ms" => request_timeout = seconds(&value()?)?,
            "--shutdown-timeout-ms" => shutdown_timeout = duration(&value()?)?,
            "--sync-interval-ms" => sync_seconds = seconds(&value()?)?,
            "--max-clock-age-ms" => max_clock_age = Some(seconds(&value()?)?),
            "--max-image-age-ms" | "--max-match-age-ms" => {
                if arrival_limit.is_some() {
                    return Err(invalid("choose one image age policy"));
                }
                let age = seconds(&value()?)?;
                arrival_limit = Some(if arg == "--max-image-age-ms" {
                    ArrivalLimit::LatestImage(age)
                } else {
                    ArrivalLimit::MatchingFrameId(age)
                });
            }
            "--allow-partial-measurements" => allow_partial = true,
            "--legacy-bypass" => bypass.legacy = true,
            "--v2-bypass" => bypass.v2 = true,
            _ => {
                return Err(invalid(format!(
                    "unknown option or invalid combination {arg}"
                )))
            }
        }
    }
    if startup_wearable {
        if active.is_some() {
            return Err(invalid("choose --startup-wearable or --subscribed-streams"));
        }
        if seen.contains("--association") && association != Association::WearableOnly {
            return Err(invalid(
                "native wearable startup requires wearable-only association",
            ));
        }
        if arrival_limit.is_some() || bypass.legacy || bypass.v2 {
            return Err(invalid(
                "native wearable startup does not use image association or predictors",
            ));
        }
        association = Association::WearableOnly;
    } else if seen.contains("--startup-calibration")
        || calibration_dir.is_some()
        || restore_frequency
        || frequency_dir.is_some()
        || discover_streams
        || expected_serial.is_some()
        || !wearable_fields.is_empty()
        || seen.contains("--startup-timeout-ms")
    {
        return Err(invalid("startup options require --startup-wearable"));
    }
    let calibration = match calibration_mode.as_str() {
        "off" => CalibrationPolicy::Off,
        "saved-profile" | "reference" => {
            let directory = setting_directory(calibration_dir, "calibration")?;
            if calibration_mode == "reference" {
                CalibrationPolicy::Reference(directory)
            } else {
                CalibrationPolicy::SavedProfile(directory)
            }
        }
        _ => {
            return Err(invalid(
                "startup calibration must be off, saved-profile or reference",
            ))
        }
    };
    let frequency_dir = if restore_frequency {
        Some(setting_directory(frequency_dir, "frequency")?)
    } else if frequency_dir.is_some() {
        return Err(invalid("--frequency-dir requires --restore-frequency"));
    } else {
        None
    };
    Ok(Some(Options {
        root: root.ok_or_else(|| invalid("--frame-dir is required"))?,
        assets,
        config: StreamConfig {
            mode: Mode::Platform(channel.ok_or_else(|| invalid("--channel is required"))?),
            association,
            allow_partial,
            max_clock_age,
            arrival_limit,
            bypass,
        },
        sync_seconds,
        streams: active,
        next_id,
        request_timeout,
        shutdown_timeout,
        startup_wearable,
        calibration,
        frequency_dir,
        discover_streams,
        expected_serial,
        wearable_fields,
        startup_timeout,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn options(args: &[&str]) -> Result<Options> {
        parse(
            ["--channel", "0", "--frame-dir", "unused"]
                .into_iter()
                .chain(args.iter().copied())
                .map(str::to_owned),
        )?
        .ok_or_else(|| invalid("missing options"))
    }

    #[test]
    fn startup_calibration_requires_wearable_startup_and_an_exact_policy() {
        assert!(options(&["--startup-calibration", "off"]).is_err());
        assert!(options(&["--calibration-dir", "profiles"]).is_err());
        assert!(options(&["--startup-wearable", "--startup-calibration", "on"]).is_err());
        assert!(matches!(
            options(&["--startup-wearable"]).unwrap().calibration,
            CalibrationPolicy::Off
        ));
        for mode in ["saved-profile", "reference"] {
            let configured = options(&[
                "--startup-wearable",
                "--startup-calibration",
                mode,
                "--calibration-dir",
                "test profiles",
            ])
            .unwrap();
            let correct_dir = match configured.calibration {
                CalibrationPolicy::SavedProfile(dir) if mode == "saved-profile" => dir,
                CalibrationPolicy::Reference(dir) if mode == "reference" => dir,
                _ => panic!("unexpected startup policy"),
            };
            assert_eq!(correct_dir, PathBuf::from("test profiles"));
        }
    }

    #[test]
    fn frequency_directory_requires_opt_in_and_wearable_startup() {
        assert!(options(&["--restore-frequency"]).is_err());
        assert!(options(&["--startup-wearable", "--frequency-dir", "hz"]).is_err());
        assert!(options(&["--startup-wearable"])
            .unwrap()
            .frequency_dir
            .is_none());
        assert_eq!(
            options(&[
                "--startup-wearable",
                "--restore-frequency",
                "--frequency-dir",
                "hz"
            ])
            .unwrap()
            .frequency_dir,
            Some(PathBuf::from("hz"))
        );
    }
}
