//! Drive the native startup owner and transfer its open channel to the stream driver.
use super::{invalid, invalid_json, read_record, stream_report, Options, Port, Record};
use serde_json::{json, Value};
use sranipal_core::{
    startup_metadata::MetadataError,
    wire::{broker::Broker, Framer, Packet},
};
use sranipal_runtime::{
    eye_startup::{CalibrationPolicy, StartupConfig, StartupError, StartupTurn, WearableStartup},
    eye_stream::{driver::EyeDriver, EyeStream},
    publication::EyePublisher,
    Result,
};
use sranipal_usb::ClockMethod;
use std::{fs::File, io::BufReader};

fn headers(packets: &[Packet]) -> Vec<[u32; 5]> {
    packets.iter().map(|p| p.message.words).collect()
}

fn add_setting_fields(row: &mut Value, owner: &WearableStartup<Port<'_>>) {
    row["startup_frequency"] = json!(owner.frequency_status());
    let observed = owner.reported_frequency();
    row["notified_output_frequency"] = json!(observed.hz);
    row["rejected_frequency_notifications"] = json!(observed.rejected);
    let status = owner.calibration_status();
    row["startup_calibration_outcome"] = json!(status.outcome);
    row["startup_calibration_rejection_status"] = json!(status.rejection_status);
    row["startup_calibration_write_pending"] = json!(status.write_pending);
    row["device_calibration_profile_id"] = json!(status.device_profile_id);
    row["calibration_profile_generation"] = json!(status.profile_generation);
    row["startup_profile_generation"] = json!(status.startup_profile_generation);
    row["device_calibration_active"] = json!(status.device_calibration_active);
}

fn fields(owner: &WearableStartup<Port<'_>>, turn: &StartupTurn, opcode: Option<u32>) -> Value {
    let mut row = json!({
        "startup": if turn.established { "streaming" } else { "waiting" },
        "pending": owner.next_request(), "protocol_version": owner.protocol_version(),
        "access_state": owner.access_state(), "metadata": turn.metadata,
        "metadata_opcode": opcode.filter(|_| turn.metadata.is_some()),
        "startup_events": headers(&turn.startup_events),
        "response_event_index": turn.response_event_index,
        "streaming_events": headers(&turn.streaming_events), "sequences": [],
        "frames_published": 0, "error": null
    });
    add_setting_fields(&mut row, owner);
    row
}

fn record(reader: &mut BufReader<File>, line: &mut Vec<u8>) -> Result<Record> {
    if !read_record(reader, line)? {
        return Err(invalid("input ended before wearable startup completed"));
    }
    let row: Record = serde_json::from_slice(line).map_err(invalid_json)?;
    if row.stop || row.channel_close_error || row.gaze_sensitivity.is_some() {
        return Err(invalid(
            "unexpected streaming or shutdown operation during startup",
        ));
    }
    Ok(row)
}

pub(super) fn run<'a>(
    options: &Options,
    port: Port<'a>,
    broker: Broker,
    reader: &mut BufReader<File>,
    line: &mut Vec<u8>,
) -> Result<(EyeDriver, Port<'a>, Broker)> {
    let trace = port.trace;
    let now = port.now;
    let mut failure = json!({ "startup": "failed", "pending": null, "sequences": [],
        "protocol_version":null, "access_state":null, "metadata":null, "metadata_opcode":null,
        "startup_events":[], "streaming_events":[], "response_event_index":null,
        "notified_output_frequency":null, "rejected_frequency_notifications":0,
        "startup_calibration_outcome": if matches!(options.calibration, CalibrationPolicy::Off) { "disabled" } else { "pending" },
        "startup_calibration_rejection_status": null,
        "startup_frequency": { "outcome": if options.frequency_dir.is_some() { "pending" } else { "disabled" },
            "write_unconfirmed": false, "saved_hz": null, "selected_mode": null },
        "startup_calibration_write_pending": false, "device_calibration_profile_id": null,
        "calibration_profile_generation": 0, "startup_profile_generation": null, "device_calibration_active": null,
        "frames_published":0 });
    let result: Result<_> = (|| {
        let first = record(reader, line)?;
        if first.sample.is_some()
            || !first.usb_hex.is_empty()
            || first.disconnect
            || first.deadline_us.is_some()
        {
            return Err(invalid(
                "first wearable startup turn must supply now_us separately from USB input",
            ));
        }
        trace.borrow_mut().prepare(first, now)?;
        let duration = u64::try_from(options.startup_timeout.as_nanos()).ok();
        let config = StartupConfig {
            expected_serial: options.expected_serial.clone(),
            discover_streams: options.discover_streams,
            wearable_fields: options.wearable_fields.clone(),
            request_timeout: options.request_timeout,
            deadline_ns: duration
                .and_then(|n| now.get().checked_add(n))
                .ok_or_else(|| invalid("startup deadline exceeds nanosecond range"))?,
        };
        let framer =
            Framer::new(options.config.mode).map_err(|_| invalid("invalid startup channel"))?;
        let output = EyePublisher::new(&options.root)?;
        let mut owner = WearableStartup::start_with_settings(
            port,
            broker,
            framer,
            config,
            now.get(),
            options.calibration.clone(),
            options.frequency_dir.clone(),
        )
        .map_err(|e| invalid(e.to_string()))?;
        trace
            .borrow_mut()
            .exchange
            .report(fields(&owner, &StartupTurn::default(), None))?;
        loop {
            failure["pending"] = json!(owner.next_request());
            let opcode = owner.next_request().map(|(_, opcode)| opcode);
            let row = record(reader, line)?;
            let supplied_clock = row.sample.is_some();
            if supplied_clock && opcode != Some(1220) {
                return Err(invalid(
                    "clock exchange supplied before the subscription request",
                ));
            }
            let deadline = trace.borrow_mut().prepare(row, now)?;
            let polled = owner.poll(&mut || Ok(now.get()), deadline);
            failure["protocol_version"] = json!(owner.protocol_version());
            failure["access_state"] = json!(owner.access_state());
            add_setting_fields(&mut failure, &owner);
            let turn = polled.map_err(|e| {
                match &e {
                    StartupError::AccessRequired { .. } => {
                        failure["startup"] = json!("access_required")
                    }
                    StartupError::Metadata(MetadataError::UnsupportedVersion { unit, .. }) => {
                        failure["metadata"] = json!(unit);
                        failure["metadata_opcode"] = json!(opcode);
                    }
                    _ => {}
                }
                invalid(e.to_string())
            })?;
            let mut row = fields(&owner, &turn, opcode);
            if !turn.established {
                if supplied_clock {
                    return Err(invalid(
                        "a startup clock sample requires the final subscribe acknowledgment",
                    ));
                }
                trace.borrow_mut().exchange.report(row)?;
                continue;
            }
            let mut established = owner
                .into_established()
                .map_err(|e| invalid(e.to_string()))?;
            let stream = EyeStream::from_established_with_output(
                options.config,
                || Ok(output),
                options.assets.as_deref(),
                &established.streams,
                established.framer,
                Default::default(),
            )?
            .with_startup_frequency(established.reported_frequency);
            let mut driver = EyeDriver::from_startup(
                stream,
                ClockMethod::Ctrl1,
                options.sync_seconds,
                1,
                turn.streaming_events,
            )?;
            let first = if supplied_clock {
                let turn = driver
                    .step(
                        &mut established.transport,
                        &mut || Ok(now.get()),
                        deadline,
                        None,
                    )
                    .map_err(|e| invalid(e.to_string()))?;
                if trace.borrow().sample.is_some() {
                    return Err(invalid(
                        "clock exchange supplied outside the final startup turn's deadline",
                    ));
                }
                Some(turn)
            } else {
                None
            };
            if let Value::Object(stream) = stream_report(&driver, first.as_ref(), false) {
                row.as_object_mut().unwrap().extend(stream);
            }
            trace.borrow_mut().exchange.report(row)?;
            return Ok((driver, established.transport, established.broker));
        }
    })();
    if let Err(error) = &result {
        failure["error"] = json!(error.to_string());
        trace.borrow_mut().exchange.report(failure)?;
    }
    result
}
