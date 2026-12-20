//! Exercise eye startup and streaming with timestamped USB transfers from stdin.
#[allow(dead_code)]
mod common;
#[path = "sranipal-eye-stream/options.rs"]
mod options;
#[path = "sranipal-eye-stream/session_io.rs"]
mod session_io;
#[path = "sranipal-eye-stream/shutdown.rs"]
mod shutdown;
#[path = "sranipal-eye-stream/startup.rs"]
mod startup;
use options::{parse, Options, HELP};

use common::{stopped, Signals};
use serde::Deserialize;
use serde_json::{json, Value};
use sranipal_core::{eye_clock::Outcome, time_sync::Sample, wire::broker::Broker};
use sranipal_runtime::{
    eye_stream::{
        driver::{DriverError, EyeDriver, StreamTransport, Turn},
        EyeStream,
    },
    Error, Result,
};
use sranipal_usb::{ClockMethod, Error as UsbError, Kind};
use std::{
    cell::{Cell, RefCell},
    collections::VecDeque,
    fs::File,
    io::{self, BufRead, BufReader, Write},
    os::fd::{AsFd, AsRawFd},
};

// Platform streaming transfers use four 16 KiB USB input requests.
const MAX_BULK: usize = 16_384;
const LINE_LIMIT: usize = MAX_BULK * 2 + 1024;
fn invalid(detail: impl Into<String>) -> Error {
    io::Error::new(io::ErrorKind::InvalidInput, detail.into()).into()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Record {
    now_us: Option<u64>,
    deadline_us: Option<u64>,
    sample: Option<[u64; 3]>,
    gaze_sensitivity: Option<f64>,
    #[serde(default)]
    usb_hex: String,
    #[serde(default)]
    disconnect: bool,
    #[serde(default)]
    stop: bool,
    write_error: Option<session_io::WriteError>,
    #[serde(default)]
    channel_close_error: bool,
}

fn nanoseconds(us: u64) -> Result<u64> {
    us.checked_mul(1000)
        .ok_or_else(|| invalid("monotonic timestamp exceeds nanosecond range"))
}

fn bulk(text: &str) -> Result<Vec<u8>> {
    if text.len() > MAX_BULK * 2 || !text.len().is_multiple_of(2) {
        return Err(invalid("invalid USB fragment length"));
    }
    text.as_bytes()
        .as_chunks::<2>()
        .0
        .iter()
        .map(|pair| {
            let digit = |b: u8| {
                char::from(b)
                    .to_digit(16)
                    .ok_or_else(|| invalid("invalid USB hex digit"))
            };
            Ok((digit(pair[0])? * 16 + digit(pair[1])?) as u8)
        })
        .collect()
}

#[derive(Default)]
struct Trace {
    pending: VecDeque<Vec<u8>>,
    sample: Option<Sample>,
    disconnect: bool,
    exchange: session_io::Exchange,
}

struct Port<'a> {
    trace: &'a RefCell<Trace>,
    now: &'a Cell<u64>,
}

impl StreamTransport for Port<'_> {
    fn sample_clock(&mut self, _: ClockMethod, _: f64) -> sranipal_usb::Result<Sample> {
        match self.trace.borrow_mut().sample.take() {
            Some(sample) => {
                self.now.set(sample.after * 1000);
                Ok(sample)
            }
            None => Err(UsbError {
                kind: Kind::Io,
                errno: libc::ETIMEDOUT,
            }),
        }
    }

    fn read_bulk(&mut self, _: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        let mut trace = self.trace.borrow_mut();
        if trace.disconnect {
            Err(UsbError {
                kind: Kind::Disconnected,
                errno: libc::ENODEV,
            })
        } else {
            Ok(trace.pending.pop_front())
        }
    }
}

impl Trace {
    fn prepare(&mut self, row: Record, now: &Cell<u64>) -> Result<u64> {
        if row.disconnect
            && (row.sample.is_some() || row.gaze_sensitivity.is_some() || !row.usb_hex.is_empty())
        {
            return Err(invalid(
                "disconnect cannot supply an exchange or USB fragment",
            ));
        }
        let us = match row.now_us {
            Some(us) => us,
            None if row.disconnect => now.get() / 1000,
            None => return Err(invalid("now_us is required")),
        };
        let start = nanoseconds(us)?;
        if start < now.get() {
            return Err(invalid("trace time went backwards"));
        }
        now.set(start);
        if let Some([before, device, after]) = row.sample {
            if before < us || after < before {
                return Err(invalid("clock exchange falls outside the turn"));
            }
            nanoseconds(after)?;
            self.sample = Some(Sample {
                before,
                device,
                after,
            });
        }
        if !row.usb_hex.is_empty() {
            if self.pending.len() == 4 {
                return Err(invalid(
                    "all four simulated USB input transfers are pending",
                ));
            }
            self.pending.push_back(bulk(&row.usb_hex)?);
        }
        self.disconnect = row.disconnect;
        self.exchange.write_error = row.write_error;
        self.exchange.channel_close_error = row.channel_close_error;
        nanoseconds(
            row.deadline_us
                .unwrap_or_else(|| us.saturating_add(250_000)),
        )
    }
}

fn stream_report(driver: &EyeDriver, turn: Option<&Turn>, disconnected: bool) -> Value {
    let stream = driver.stream();
    let stats = stream.stats();
    let events = stream.event_stats();
    let sequences = turn.map_or(&[][..], |t| t.sequences.as_slice());
    let clock_outcome = turn
        .and_then(|t| t.clock_outcome)
        .map(|outcome| match outcome {
            Outcome::Accepted => "accepted",
            Outcome::Slow => "slow",
            Outcome::NoSample => "no-sample",
            Outcome::NotSubmitted => "not-submitted",
        });
    let controls: Vec<_> = turn
        .into_iter()
        .flat_map(|t| &t.controls)
        .map(|p| p.message.words)
        .collect();
    json!({
            "sequences": sequences, "controls": controls, "disconnected": disconnected,
            "polled": turn.map(|t| t.polled), "clock_outcome": clock_outcome,
            "frames_published": stats.frames_published,
            "unsynchronized_measurements": stats.unsynchronized_measurements,
            "clock_age_dropped_measurements": stats.clock_age_dropped_measurements,
            "streaming_wearable_events": stats.streaming_wearable_events,
            "wearable_convergence": stream.wearable_convergence(),
            "streaming_image_events": stats.streaming_image_events,
            "expired_image_samples": events.expired_image_samples,
            "expired_match_samples": events.expired_match_samples,
            "expired_partial_images": events.expired_partial_images,
            "offset_us": stream.offset_us(),
            "notified_output_frequency": stream.reported_frequency().hz,
            "rejected_frequency_notifications": stream.reported_frequency().rejected,
    })
}

fn write_report(row: &Value) -> Result<()> {
    let mut out = io::stdout().lock();
    serde_json::to_writer(&mut out, row).map_err(io::Error::other)?;
    out.write_all(b"\n")?;
    out.flush()?;
    Ok(())
}

// Check for termination even when the writer keeps an incomplete line in its pipe.
fn read_record(reader: &mut BufReader<File>, line: &mut Vec<u8>) -> Result<bool> {
    line.clear();
    loop {
        if stopped(None) {
            return Ok(false);
        }
        if reader.buffer().is_empty() {
            let mut fd = libc::pollfd {
                fd: reader.get_ref().as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            };
            match unsafe { libc::poll(&mut fd, 1, 100) } {
                0 => continue,
                -1 => {
                    let e = io::Error::last_os_error();
                    if e.kind() == io::ErrorKind::Interrupted {
                        continue;
                    }
                    return Err(e.into());
                }
                _ => (),
            }
        }
        let bytes = match reader.fill_buf() {
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            result => result?,
        };
        if bytes.is_empty() {
            return Ok(!line.is_empty());
        }
        let end = bytes.iter().position(|b| *b == b'\n');
        let n = end.unwrap_or(bytes.len());
        if n + line.len() > LINE_LIMIT {
            return Err(invalid("trace line exceeds maximum length"));
        }
        line.extend_from_slice(&bytes[..n]);
        reader.consume(n + usize::from(end.is_some()));
        if end.is_some() {
            return Ok(true);
        }
    }
}

fn run(options: Options) -> Result<()> {
    let _signals = Signals::install()?;
    let input = File::from(io::stdin().as_fd().try_clone_to_owned()?);
    let mut reader = BufReader::new(input);
    let mut line = Vec::new();
    let trace = RefCell::new(Trace::default());
    let now = Cell::new(0);
    let port = Port {
        trace: &trace,
        now: &now,
    };
    let broker =
        Broker::starting_at(64, options.next_id).map_err(|_| invalid("invalid broker capacity"))?;
    let (mut driver, mut port, mut broker) = if options.startup_wearable {
        startup::run(&options, port, broker, &mut reader, &mut line)?
    } else {
        let stream = match &options.streams {
            Some(active) => EyeStream::open_subscribed(
                options.config,
                &options.root,
                options.assets.as_deref(),
                active,
            ),
            None => EyeStream::open(options.config, &options.root, options.assets.as_deref()),
        }?;
        let driver = EyeDriver::new(stream, ClockMethod::Ctrl1, options.sync_seconds, 1)?;
        (driver, port, broker)
    };
    while read_record(&mut reader, &mut line)? {
        let row: Record = serde_json::from_slice(&line).map_err(invalid_json)?;
        if row.stop {
            if !options.startup_wearable && options.streams.is_none() {
                return Err(invalid(
                    "stop requires negotiated subscriptions from startup or --subscribed-streams",
                ));
            }
            if row.disconnect
                || !row.usb_hex.is_empty()
                || row.sample.is_some()
                || row.gaze_sensitivity.is_some()
                || row.deadline_us.is_some()
            {
                return Err(invalid("stop requires a separate turn from stream I/O"));
            }
            trace.borrow_mut().prepare(row, &now)?;
            return shutdown::run(
                &mut driver,
                &options,
                &mut broker,
                &mut port,
                &mut reader,
                &mut line,
            );
        }
        if row.write_error.is_some() || row.channel_close_error {
            return Err(invalid(
                "session write or close fault supplied during streaming",
            ));
        }
        let sensitivity = row.gaze_sensitivity;
        let deadline = trace.borrow_mut().prepare(row, &now)?;
        if let Some(factor) = sensitivity {
            driver.set_gaze_sensitivity(factor)?;
        }
        let turn = driver.step(&mut port, &mut || Ok(now.get()), deadline, None);
        let trace = trace.borrow();
        match turn {
            Ok(turn) if !trace.disconnect => {
                if trace.sample.is_some() {
                    return Err(invalid("clock exchange supplied on an unscheduled turn"));
                }
                write_report(&stream_report(&driver, Some(&turn), false))?;
            }
            Err(DriverError::Usb(e)) if trace.disconnect && e.kind == Kind::Disconnected => {
                write_report(&stream_report(&driver, None, true))?;
                return Ok(());
            }
            Ok(_) => return Err(invalid("disconnect turn must allow a USB read")),
            Err(error) => return Err(invalid(error.to_string())),
        }
    }
    if stopped(None) {
        driver.close()
    } else {
        if !trace.borrow().pending.is_empty() {
            return Err(invalid("trace ended before queued transfers were read"));
        }
        driver.finish()
    }
}

fn invalid_json(err: serde_json::Error) -> Error {
    invalid(format!("invalid trace record: {err}"))
}

fn main() {
    let result = parse(std::env::args().skip(1)).and_then(|args| match args {
        Some(options) => run(options),
        None => {
            print!("{HELP}");
            Ok(())
        }
    });
    if let Err(err) = result {
        eprintln!("Eye stream failed: {err}");
        std::process::exit(1);
    }
}
