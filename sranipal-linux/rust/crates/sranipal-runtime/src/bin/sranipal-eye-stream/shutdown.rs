//! Scripted transport turns for acknowledged shutdown.
use super::{invalid, invalid_json, read_record, Options, Port, Record};
use serde_json::json;
use sranipal_core::wire::broker::Broker;
use sranipal_runtime::{
    eye_stream::driver::{EyeDriver, ShutdownConfig},
    Result,
};
use std::{fs::File, io::BufReader};

pub(super) fn run(
    driver: &mut EyeDriver,
    options: &Options,
    broker: &mut Broker,
    port: &mut Port<'_>,
    reader: &mut BufReader<File>,
    line: &mut Vec<u8>,
) -> Result<()> {
    let now = port.now;
    let trace = port.trace;
    let hard_deadline = u64::try_from(options.shutdown_timeout.as_nanos())
        .ok()
        .and_then(|ns| now.get().checked_add(ns))
        .ok_or_else(|| invalid("shutdown deadline exceeds nanosecond range"))?;
    let config = ShutdownConfig {
        outgoing: options.config.mode,
        request_timeout: options.request_timeout,
        deadline_ns: hard_deadline,
        guard: Default::default(),
    };
    let result: Result<()> = (|| {
        let mut stop = driver
            .start_shutdown(port, broker, config, now.get(), None)
            .map_err(|e| invalid(e.to_string()))?;
        loop {
            let stream = stop.stream();
            trace.borrow_mut().exchange.report(json!({
                "shutdown": "waiting", "frames_published": stream.stats().frames_published,
                "notified_output_frequency": stream.reported_frequency().hz,
                "rejected_frequency_notifications": stream.reported_frequency().rejected,
                "sequences": [], "error": null
            }))?;
            if !read_record(reader, line)? {
                let why = if super::stopped(None) {
                    "trace interrupted during shutdown"
                } else {
                    "input ended before acknowledged shutdown completed"
                };
                return Err(invalid(why));
            }
            let row: Record = serde_json::from_slice(line).map_err(invalid_json)?;
            if row.stop || row.sample.is_some() || row.gaze_sensitivity.is_some() {
                return Err(invalid("unexpected stream operation during shutdown"));
            }
            let until = trace.borrow_mut().prepare(row, now)?;
            if stop
                .poll(&mut || Ok(now.get()), until)
                .map_err(|e| invalid(e.to_string()))?
            {
                return Ok(());
            }
        }
    })();
    let stream = driver.stream();
    trace.borrow_mut().exchange.report(json!({
        "shutdown": if result.is_ok() { "closed" } else { "failed" },
        "frames_published": stream.stats().frames_published,
        "notified_output_frequency": stream.reported_frequency().hz,
        "rejected_frequency_notifications": stream.reported_frequency().rejected,
        "sequences": [], "error": result.as_ref().err().map(ToString::to_string)
    }))?;
    result
}
