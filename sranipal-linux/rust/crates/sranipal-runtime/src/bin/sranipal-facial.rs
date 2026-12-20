//! Opt-in standalone facial producer. No Python imports or vendor executables.
use sranipal_runtime::{
    facial::{Camera, Processor, Runtime, Source, Step, SystemClock},
    publication::{FacialOutputs, Publisher},
    replay::Replay,
    Error, Result,
};
use sranipal_v4l2::{
    discovery::{self, Choice},
    sys::System,
    Candidate, Device, Kind,
};
mod common;
use common::{stopped, waiting, Signals, STOP};
use std::{
    sync::atomic::Ordering,
    time::{Duration, Instant},
};
#[path = "sranipal-facial/diagnostics.rs"]
mod diagnostics;
use diagnostics::{mean_ms, Monitor};
#[path = "sranipal-facial/options.rs"]
mod options;
use options::{parse, Options, Packing, HELP};
fn find_camera(o: &Options, original: Option<&Candidate>) -> Result<Option<Candidate>> {
    let mut cameras = discovery::discover(&mut System, std::path::Path::new("/sys"))?;
    if let Some(id) = &o.usb_id {
        cameras.retain(|camera| camera.candidate.usb_id.as_ref() == Some(id));
    }
    if let Some(expected) = &o.camera_id {
        let mut matching = Vec::new();
        for camera in cameras {
            if discovery::camera_id(&camera.candidate)? == *expected {
                matching.push(camera);
            }
        }
        cameras = matching;
    }
    if original.is_none()
        && !cameras
            .iter()
            .any(|c| o.node.as_ref().is_none_or(|n| n == &c.candidate.node))
    {
        return Ok(None);
    }
    let choice = if let Some(id) = original {
        Choice::Reconnect(id)
    } else if let Some(node) = o.node.as_deref() {
        Choice::Node(node)
    } else {
        Choice::Auto { confirmed: false }
    };
    let index = discovery::select(&cameras, choice, |c| Device::probe(System, c))?;
    Ok(Some(cameras[index].candidate.clone()))
}
fn select_reconnected(o: &Options, original: &Candidate) -> Result<Candidate> {
    find_camera(o, Some(original))?.ok_or_else(camera_missing)
}
fn camera_missing() -> Error {
    Error::Camera(sranipal_v4l2::Error {
        kind: Kind::NotFound,
        errno: 0,
    })
}
fn open_camera(
    o: &Options,
    candidate: &Candidate,
    deadline: Option<Instant>,
) -> Result<(Box<dyn Source>, bool, Option<f64>)> {
    let mut device = Device::open(System, candidate)?;
    device.start_facial(
        o.sensor
            | if matches!(o.packing, Packing::Query) {
                4
            } else {
                0
            },
    )?;
    let swap = match o.packing {
        Packing::Native => false,
        Packing::Swapped => true,
        Packing::Query => device
            .sensor_status
            .packing
            .ok_or(Error::Invalid("camera packing unavailable"))?,
    };
    let fps = device.fps();
    Ok((
        Box::new(Camera {
            device,
            timeout: Duration::from_secs_f64(o.timeout),
            deadline,
            stop_requested: || STOP.load(Ordering::Relaxed),
        }),
        swap,
        fps,
    ))
}
fn retryable(e: &Error) -> bool {
    matches!(e,Error::Camera(e) if !matches!(e.errno,libc::EACCES|libc::EPERM)&&matches!(e.kind,Kind::Io|Kind::Identity|Kind::Frame|Kind::NotFound|Kind::Reconnect))
}
// A selected device can disappear between discovery and open. Permission and
// camera setup failures retain their own error rather than looping on startup.
fn disappeared(e: &Error) -> bool {
    matches!(e, Error::Camera(c) if c.kind == Kind::Identity ||
        c.kind == Kind::Io && matches!(c.errno, libc::ENOENT | libc::ENODEV | libc::ENXIO | libc::ESHUTDOWN))
}

fn select_initial(
    o: &Options,
    deadline: Option<Instant>,
    mut scan: impl FnMut() -> Result<Option<Candidate>>,
) -> Result<Option<Candidate>> {
    let probe_deadline = Instant::now() + o.device_wait;
    while !stopped(deadline) {
        let until = match scan() {
            Ok(Some(candidate)) => return Ok((!stopped(deadline)).then_some(candidate)),
            Ok(None) if o.wait_for_first_camera => deadline,
            Ok(None) => Some(probe_deadline),
            Err(Error::Camera(c)) if c.kind == Kind::NotFound => Some(probe_deadline),
            Err(error) => return Err(error),
        };
        if until.is_some_and(|d| Instant::now() >= d) {
            if stopped(deadline) {
                break;
            }
            return Err(camera_missing());
        }
        let next = Instant::now() + Duration::from_millis(250);
        waiting(until.map_or(next, |d| d.min(next)), deadline);
    }
    Ok(None)
}

fn retry_open<T>(
    o: &Options,
    deadline: Option<Instant>,
    attempts: &mut u64,
    mut open: impl FnMut() -> Result<T>,
) -> Result<T> {
    let limit = o.reconnect.ok_or(Error::Invalid("reconnect disabled"))?;
    let mut tries = 0u64;
    loop {
        waiting(Instant::now() + o.retry, deadline);
        if stopped(deadline) {
            return Err(Error::Closed);
        }
        *attempts += 1;
        tries += 1;
        let error = match open() {
            Ok(value) => return Ok(value),
            Err(error) => error,
        };
        // While the original USB interface re-enumerates, several nodes
        // may temporarily pass its identity and format checks.
        let ambiguous = matches!(&error, Error::Camera(camera) if camera.kind == Kind::Ambiguous);
        if !(ambiguous || retryable(&error)) || (limit != 0 && tries >= u64::from(limit)) {
            return Err(error);
        }
    }
}
fn run(o: Options) -> Result<()> {
    let _signals = Signals::install()?;
    // Validate/replay-open and load weights before locks or any device access.
    let replay = o.replay.as_deref().map(Replay::open).transpose()?;
    let processor = Processor::load(&o.assets, o.versions)?;
    let publisher = Publisher::new(&o.output, o.versions, o.preview)?;
    if STOP.load(Ordering::Relaxed) {
        return if o.require_fresh {
            Err(Error::NoFreshOutput)
        } else {
            Ok(())
        };
    }
    let initial_deadline = o
        .duration
        .filter(|_| o.wait_for_first_camera)
        .map(|d| Instant::now() + d);
    let original = if o.live {
        let Some(candidate) = select_initial(&o, initial_deadline, || find_camera(&o, None))?
        else {
            return if o.require_fresh {
                Err(Error::NoFreshOutput)
            } else {
                Ok(())
            };
        };
        Some(candidate)
    } else {
        None
    };
    let source_id = if let Some(camera) = &original {
        discovery::camera_id(camera)?
    } else {
        format!(
            "replay:{}",
            o.replay.as_ref().unwrap().canonicalize()?.display()
        )
    };
    let mut outputs = FacialOutputs::new(publisher, &o.output, &source_id, o.hosted_input)?;
    let started = Instant::now();
    let deadline = initial_deadline.or_else(|| o.duration.map(|d| started + d));
    let mut attempts = 0u64;
    let mut reconnections = 0u64;
    let (source, swap, fps) = if let Some(id) = &original {
        match open_camera(&o, id, deadline) {
            Err(e) if o.reconnect.is_some() && disappeared(&e) => {
                let result = retry_open(&o, deadline, &mut attempts, || {
                    open_camera(&o, &select_reconnected(&o, id)?, deadline)
                });
                if matches!(result, Err(Error::Closed)) && stopped(deadline) {
                    return if o.require_fresh {
                        Err(Error::NoFreshOutput)
                    } else {
                        Ok(())
                    };
                }
                reconnections += 1;
                result?
            }
            other => other?,
        }
    } else {
        (
            Box::new(replay.unwrap()) as Box<dyn Source>,
            matches!(o.packing, Packing::Swapped),
            None,
        )
    };
    outputs.begin_generation()?;
    let mut rt = Runtime::new(source, processor, outputs, SystemClock, swap, o.timestamp);
    rt.metrics.camera_reported_fps = fps;
    let mut monitor = o.diagnostics.then(|| Monitor::start(&o, &rt)).transpose()?;
    let mut next = Instant::now();
    let mut failure = None;
    let mut eof = false;
    while !stopped(deadline) {
        let result = rt.step();
        let recover = match &result {
            Err(e) => rt.metrics.failure_stage == Some("capture") && retryable(e),
            Ok(Step::Timeout) => rt.metrics.consecutive_wait_timeouts >= 2,
            _ => false,
        };
        if recover && o.reconnect.is_some() {
            if let Some(monitor) = &mut monitor {
                monitor.update(&rt, "reconnecting", true)?;
            }
            let reopened = rt.reopen_with(|| {
                retry_open(&o, deadline, &mut attempts, || {
                    let id = original
                        .as_ref()
                        .ok_or(Error::Invalid("reconnect requires a live camera"))?;
                    let candidate = select_reconnected(&o, id)?;
                    open_camera(&o, &candidate, deadline)
                })
            });
            match reopened.and_then(|()| rt.sink.begin_generation()) {
                Ok(()) => {
                    reconnections += 1;
                    if let Some(monitor) = &mut monitor {
                        monitor.update(&rt, "running", true)?;
                    }
                }
                Err(Error::Closed) if stopped(deadline) => break,
                Err(e) => {
                    failure = Some(e);
                    break;
                }
            }
            continue;
        }
        if let Some(monitor) = &mut monitor {
            let state = if result.is_err() { "failed" } else { "running" };
            monitor.update(&rt, state, !matches!(result, Ok(Step::Published)))?;
        }
        match result {
            Ok(Step::Published) => {
                if let Some(interval) = o.replay_interval {
                    next += interval;
                    waiting(next, deadline);
                }
            }
            Ok(Step::Timeout) => {}
            Ok(Step::End) => {
                eof = !o.live;
                waiting(Instant::now() + o.hold, deadline);
                break;
            }
            Err(e) => {
                failure = Some(e);
                break;
            }
        }
    }
    let end_ns = sranipal_runtime::monotonic_ns()?;
    let fresh = rt
        .metrics
        .last_sdk_stamp_ns
        .and_then(|stamp| end_ns.checked_sub(stamp))
        .is_some_and(|age| age <= 500_000_000);
    if o.require_fresh && !fresh && failure.is_none() {
        failure = Some(Error::NoFreshOutput);
    }
    let info = rt.source.info();
    let cleanup = rt.close();
    let error = failure.as_ref().map(ToString::to_string);
    let cleanup_error = cleanup.as_ref().err().map(ToString::to_string);
    let metrics = &rt.metrics;
    println!(
        "{}",
        serde_json::json!({
            "mode": if o.live { "live" } else { "replay" },
            "sdk_hosted": false, "fresh_output_at_end": fresh,
            "effective_packing": if rt.swap { "swap-halves" } else { "native" },
            "stream_start_exchange": info.get("stream_start_exchange"),
            "hosted_input": rt.sink.hosted_status(),
            "metrics": metrics, "source": info, "model_runs": rt.processor.predictor.info()[7],
            "elapsed_seconds": started.elapsed().as_secs_f64(),
            "mean_tracker_processing_ms": mean_ms(metrics.processing_total_ns,metrics.processing_samples),
            "mean_capture_to_output_ms": if o.live { mean_ms(metrics.capture_to_output_total_ns,metrics.capture_to_output_samples) } else { None },
            "reconnect_attempts": attempts, "reconnections": reconnections,
            "eof": eof, "interrupted": STOP.load(Ordering::Relaxed), "error": error, "cleanup_error": cleanup_error
        })
    );
    if let Some(e) = failure {
        return Err(e);
    }
    cleanup
}
fn main() {
    let result = match parse(std::env::args().skip(1)) {
        Ok(Some(o)) => run(o),
        Ok(None) => {
            print!("{HELP}");
            Ok(())
        }
        Err(e) => Err(e),
    };
    if let Err(e) = result {
        eprintln!("Facial runtime failed: {e}");
        std::process::exit(if matches!(e, Error::NoFreshOutput) {
            2
        } else {
            1
        });
    }
}
#[cfg(test)]
#[path = "sranipal-facial/tests.rs"]
mod tests;
