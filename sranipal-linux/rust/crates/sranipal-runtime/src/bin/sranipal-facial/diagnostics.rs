use super::*;
use serde_json::{json, Value};
use sranipal_runtime::{
    facial::{Clock, Predictor},
    facial_diagnostics::FacialDiagnostics,
};

pub(super) fn mean_ms(ns: u64, samples: u64) -> Option<f64> {
    (samples != 0).then(|| ns as f64 / samples as f64 / 1e6)
}

fn snapshot<S: Source, P: Predictor, C: Clock>(
    rt: &Runtime<S, P, FacialOutputs, C>,
    live: bool,
    state: &str,
) -> Result<Value> {
    let metrics = &rt.metrics;
    let info = rt.source.info();
    let input = rt.sink.hosted_status().unwrap_or(Value::Null);
    let running = state == "running";
    let mut status = json!({
        "schema": 1, "module": "face", "runtime_state": state,
        "mode": if live { "live" } else { "replay" },
        "snapshot_monotonic_ns": sranipal_runtime::monotonic_ns()?,
        "numeric_backend": "rust", "inference_backend": "rust",
        "frames_published": metrics.frames_published,
        "effective_packing": if rt.swap { "swap-halves" } else { "native" },
        "pixel_changes": metrics.pixel_changes,
        "frame_wait_timeouts": metrics.frame_wait_timeouts,
        "consecutive_wait_timeouts": metrics.consecutive_wait_timeouts,
        "dual_presence_samples": metrics.presence_samples,
        "dual_presence_above_threshold": metrics.presence_above_threshold,
        "dual_expression_gate_frames": metrics.expression_gate_frames,
        "mean_tracker_processing_ms": mean_ms(metrics.processing_total_ns, metrics.processing_samples),
        "camera_reported_fps": metrics.camera_reported_fps,
        "host_capture_interval_ns": metrics.capture_interval_ns,
        "capture_to_output_samples": if live { metrics.capture_to_output_samples } else { 0 },
        "mean_capture_to_output_ms": if live { mean_ms(metrics.capture_to_output_total_ns, metrics.capture_to_output_samples) } else { None },
        "captures_over_frame_interval": (live && metrics.camera_reported_fps.is_some() && metrics.capture_to_output_samples > 0).then_some(metrics.captures_over_frame_interval),
        "last_frame_monotonic_ns": metrics.last_frame_monotonic_ns.filter(|_| running),
        "facial_input": input.get("server"),
        "hosted_feed_errors": 0, "last_hosted_feed_error": Value::Null,
        "input_publication_errors": input["hook_errors"].as_u64().unwrap_or(0),
        "last_input_publication_error": input.get("last_hook_error"),
        "failure_stage": if state == "reconnecting" { Some("capture") } else { metrics.failure_stage },
    });
    for key in [
        "damaged_frames",
        "short_frames",
        "missing_driver_frames",
        "superseded_frames",
        "driver_sequence_discontinuities",
        "driver_frame_age_ms",
        "stream_start_exchange",
    ] {
        status[key] = info[key].clone();
    }
    Ok(status)
}

pub(super) struct Monitor {
    server: FacialDiagnostics,
    live: bool,
    next_update: Instant,
}

impl Monitor {
    pub(super) fn start<S: Source, P: Predictor, C: Clock>(
        options: &Options,
        runtime: &Runtime<S, P, FacialOutputs, C>,
    ) -> Result<Self> {
        let server = FacialDiagnostics::start(
            &options.output,
            &snapshot(runtime, options.live, "running")?,
        )?;
        Ok(Self {
            server,
            live: options.live,
            next_update: Instant::now(),
        })
    }

    pub(super) fn update<S: Source, P: Predictor, C: Clock>(
        &mut self,
        runtime: &Runtime<S, P, FacialOutputs, C>,
        state: &str,
        force: bool,
    ) -> Result<()> {
        let now = Instant::now();
        if force || now >= self.next_update {
            self.server.update(&snapshot(runtime, self.live, state)?)?;
            self.next_update = now + Duration::from_millis(50);
        }
        Ok(())
    }
}
