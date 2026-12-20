//! Produce SDK eye frames from a regular capture file in an explicit output directory.
mod common;
use common::{stopped, waiting, Signals};
use sranipal_core::wire::Mode;
use sranipal_runtime::{
    eye_events::{Association, EyeEvents},
    eye_parameters::Server,
    eye_processing::EyeBypass,
    eye_replay::{EyeReplay, Format},
    eye_stream::{
        gaze::{CameraGaze, DEFAULT_SENSITIVITY},
        EyeFramePipeline,
    },
    publication::EyePublisher,
    Error, Result,
};
use std::{
    collections::HashSet,
    path::PathBuf,
    time::{Duration, Instant},
};

const HELP: &str = "\
sranipal-eye-replay --input FILE --frame-dir DIR [options]

  --format timed-eye|service|usb|platform-usb   Default timed-eye (SREYET01/02/03)
  --assets DIR                 Model asset root, required for image modes
  --association POLICY         htc-buffer, latest-image, matching-frame-id, wearable-only
                               Uses the recorded policy, or htc-buffer on older/raw inputs
  --allow-partial-measurements Accept missing wearable fields with their validity cleared
  --clock-offset-us SIGNED     Required for raw inputs; timed-eye supplies an offset per event
  --length-mode MODE           Required for usb: total or excludes-prefix
  --channel N                  Required for platform-usb: 0..11
  --legacy-bypass              Use measurement bypass for the legacy eye predictor
  --v2-bypass                  Use measurement bypass for the v2 eye predictor
  --event-interval-ms N        Delay between recorded events (0..5000, default 0)
  --hold-last-ms N             Leave the last frame available briefly (0..5000, default 0)

Replay removes its eye.frame on EOF, failure, Ctrl+C or SIGTERM. Use a private test directory.
";

struct Options {
    input: PathBuf,
    output: PathBuf,
    assets: Option<PathBuf>,
    format: Format,
    association: Option<Association>,
    allow_partial: bool,
    bypass: EyeBypass,
    interval: Duration,
    hold: Duration,
}

fn milliseconds(value: &str) -> Result<Duration> {
    let ms = value
        .parse::<u64>()
        .ok()
        .filter(|n| *n <= 5000)
        .ok_or(Error::Invalid(
            "delay must be an integer in 0..5000 milliseconds",
        ))?;
    Ok(Duration::from_millis(ms))
}

fn parse(mut args: impl Iterator<Item = String>) -> Result<Option<Options>> {
    let (mut input, mut output, mut assets) = (None, None, None);
    let (mut offset, mut association, mut length_mode, mut channel) = (None, None, None, None);
    let mut format = String::from("timed-eye");
    let mut partial = false;
    let mut bypass = EyeBypass::default();
    let (mut interval, mut hold) = (Duration::ZERO, Duration::ZERO);
    let mut seen = HashSet::new();
    while let Some(arg) = args.next() {
        if !seen.insert(arg.clone()) {
            return Err(Error::Invalid("duplicate option"));
        }
        if arg == "--help" || arg == "-h" {
            if seen.len() == 1 && args.next().is_none() {
                return Ok(None);
            }
            return Err(Error::Invalid("--help must be used alone"));
        }
        let mut value = || {
            args.next()
                .filter(|v| !v.starts_with("--"))
                .ok_or(Error::Invalid("option requires a value"))
        };
        match arg.as_str() {
            "--input" => input = Some(PathBuf::from(value()?)),
            "--assets" => assets = Some(PathBuf::from(value()?)),
            "--frame-dir" => output = Some(PathBuf::from(value()?)),
            "--format" => format = value()?,
            "--association" => association = Some(Association::parse(&value()?)?),
            "--allow-partial-measurements" => partial = true,
            "--legacy-bypass" => bypass.legacy = true,
            "--v2-bypass" => bypass.v2 = true,
            "--clock-offset-us" => {
                offset = Some(
                    value()?
                        .parse::<i64>()
                        .map_err(|_| Error::Invalid("invalid signed clock offset"))?,
                )
            }
            "--length-mode" => length_mode = Some(value()?),
            "--channel" => {
                channel = Some(
                    value()?
                        .parse::<u32>()
                        .ok()
                        .filter(|&n| n < 12)
                        .ok_or(Error::Invalid("channel must be in 0..11"))?,
                )
            }
            "--hold-last-ms" => hold = milliseconds(&value()?)?,
            "--event-interval-ms" => interval = milliseconds(&value()?)?,
            _ => {
                return Err(Error::Invalid(
                    "unknown option or invalid --help combination",
                ))
            }
        }
    }
    if (format == "platform-usb") != channel.is_some() || (format == "usb") != length_mode.is_some()
    {
        return Err(Error::Invalid("--channel belongs to platform-usb, and --length-mode belongs to usb; each is required for its format"));
    }
    let format = if format == "timed-eye" {
        if offset.is_some() {
            return Err(Error::Invalid(
                "timed eye captures already contain clock offsets",
            ));
        }
        Format::Timed
    } else {
        let mode = match format.as_str() {
            "service" => Mode::Service,
            "platform-usb" => Mode::Platform(channel.unwrap()),
            "usb" => match length_mode.as_deref() {
                Some("total") => Mode::Total,
                Some("excludes-prefix") => Mode::ExcludesPrefix,
                _ => return Err(Error::Invalid("unknown USB length mode")),
            },
            _ => return Err(Error::Invalid("unknown eye capture format")),
        };
        Format::Raw {
            mode,
            offset_us: offset.ok_or(Error::Invalid("raw eye replay requires --clock-offset-us"))?,
        }
    };
    Ok(Some(Options {
        input: input.ok_or(Error::Invalid("--input is required"))?,
        output: output.ok_or(Error::Invalid("--frame-dir is required"))?,
        assets,
        format,
        association,
        allow_partial: partial,
        bypass,
        interval,
        hold,
    }))
}

fn run(o: Options) -> Result<()> {
    let _signals = Signals::install()?;
    let mut replay = EyeReplay::open(&o.input, o.format, o.association, o.allow_partial)?;
    replay.check_output(&o.output)?;
    let mut pipeline = EyeFramePipeline::load(replay.association, o.assets.as_deref(), o.bypass)?;
    let mut events = EyeEvents::new(replay.association, replay.allow_partial);
    let mut output = EyePublisher::new(&o.output)?;
    let mut gaze = CameraGaze::new(DEFAULT_SENSITIVITY)?;
    let mut parameters = Server::bind(&o.output)?;
    output.announce_streaming(replay.association != Association::WearableOnly)?;
    let (mut records, mut published) = (0u64, 0u64);
    let mut last_sequence = None;
    let mut eof = false;
    let result = (|| -> Result<()> {
        while !stopped(None) {
            pipeline.service_parameters(&mut parameters, &mut gaze, &events, &mut output)?;
            let Some(record) = replay.next_record()? else {
                eof = true;
                if published == 0 {
                    return Err(Error::Invalid("capture produced no SDK eye frames"));
                }
                wait_with_parameters(
                    o.hold,
                    &mut gaze,
                    &mut parameters,
                    &events,
                    &mut pipeline,
                    &mut output,
                )?;
                break;
            };
            records += 1;
            if let Some(mut sample) = events.feed_message(&record.message, record.offset_us)? {
                let now_ns = sranipal_runtime::monotonic_ns()?;
                let frame = pipeline.process_with_gaze(&mut sample, &mut gaze, now_ns)?;
                output.publish(&frame, now_ns)?;
                last_sequence = Some(sample.sequence);
                published += 1;
            }
            wait_with_parameters(
                o.interval,
                &mut gaze,
                &mut parameters,
                &events,
                &mut pipeline,
                &mut output,
            )?;
        }
        Ok(())
    })();
    let calibration_needed = events.is_user_calibration_needed().ok();
    let convergence = events.wearable_convergence();
    let foveated_record = events
        .latest_foveated_record()
        .map(|row| row.iter().map(|b| format!("{b:02x}")).collect::<String>());
    events.close();
    drop(parameters);
    let cleanup = output.close();
    let stats = events.stats();
    println!(
        "{}",
        serde_json::json!({
            "mode":"replay", "association":replay.association.name(), "allow_partial_measurements":replay.allow_partial,
            "records":records, "frames_published":published, "last_sequence":last_sequence,
            "rejected_wearable_samples":stats.rejected_wearable_samples,
            "rejected_image_events":stats.rejected_image_events, "mismatched_image_pairs":stats.mismatched_image_pairs,
            "calibration_needed_at_last_measurement":calibration_needed,
            "wearable_convergence":convergence,
            "foveated_samples":stats.foveated_samples, "rejected_foveated_events":stats.rejected_foveated_events,
            "last_foveated_callback_hex":foveated_record,
            "model_runs":pipeline.model_runs(), "cache_hits":pipeline.cache_hits(),
            "eof":eof, "interrupted":stopped(None),
            "error":result.as_ref().err().map(ToString::to_string),
            "cleanup_error":cleanup.as_ref().err().map(ToString::to_string),
        })
    );
    result?;
    cleanup
}

fn wait_with_parameters(
    delay: Duration,
    gaze: &mut CameraGaze,
    server: &mut Server,
    events: &EyeEvents,
    pipeline: &mut EyeFramePipeline,
    output: &mut EyePublisher,
) -> Result<()> {
    let deadline = Instant::now() + delay;
    while !stopped(None) {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        pipeline.service_parameters(server, gaze, events, output)?;
        waiting(
            deadline.min(Instant::now() + Duration::from_millis(2)),
            None,
        );
    }
    Ok(())
}

fn main() {
    let result = parse(std::env::args().skip(1)).and_then(|options| match options {
        Some(options) => run(options),
        None => {
            print!("{HELP}");
            Ok(())
        }
    });
    if let Err(error) = result {
        eprintln!("Eye replay failed: {error}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn with(extra: &str) -> Result<Option<Options>> {
        let args = ["--input", "capture", "--frame-dir", "output"]
            .into_iter()
            .chain(extra.split_whitespace())
            .map(str::to_owned);
        parse(args)
    }

    #[test]
    fn options_reject_ambiguous_clock_envelope_and_extra_delay() {
        for invalid in [
            "--clock-offset-us 123",
            "--format service",
            "--format usb --clock-offset-us 1",
            "--format service --clock-offset-us 1 --length-mode total",
            "--channel 1",
            "--format platform-usb --channel 12 --clock-offset-us -1",
            "--hold-last-ms 5001",
            "--event-interval-ms -1",
            "--legacy-bypass --legacy-bypass",
            "--association invalid",
            "--help",
        ] {
            assert!(with(invalid).is_err(), "{invalid}");
        }
        assert!(matches!(
            with("--format usb --clock-offset-us -123 --length-mode excludes-prefix")
                .unwrap()
                .unwrap()
                .format,
            Format::Raw {
                mode: Mode::ExcludesPrefix,
                offset_us: -123
            }
        ));
        assert!(with("").unwrap().unwrap().hold.is_zero());
    }

    #[test]
    fn collision_with_output_preserves_recording() {
        let dir =
            std::env::temp_dir().join(format!("sranipal-eye-replay-cli-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let input = dir.join("eye.frame");
        let data = b"SREYET02\x03";
        std::fs::write(&input, data).unwrap();
        let r = EyeReplay::open(&input, Format::Timed, None, false).unwrap();
        assert!(r.check_output(&dir).is_err());
        assert_eq!(std::fs::read(input).unwrap(), data);
        std::fs::remove_dir_all(dir).unwrap();
    }
}
