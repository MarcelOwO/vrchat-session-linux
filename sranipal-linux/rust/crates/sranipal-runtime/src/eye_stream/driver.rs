//! Clock and input turns for one already-established tracking session. The
//! caller owns the USB channel, its control-reply dispatcher and SDK requests.
mod shutdown;
use super::{Dispatch, EyeStream};
use crate::{Error, Result};
pub use shutdown::{ShutdownConfig, ShutdownGuard, StoppingEye};
use sranipal_core::{
    eye_clock::{pump_action, Completion, Outcome, PumpAction, Schedule},
    time_sync::Sample,
    wire::Packet,
};
use sranipal_usb::{sys::Kernel, ClockMethod, Device, Error as UsbError, Kind};
use std::fmt;

/// Both transport operations use absolute CLOCK_MONOTONIC deadlines in seconds.
pub trait StreamTransport {
    fn sample_clock(&mut self, method: ClockMethod, deadline: f64) -> sranipal_usb::Result<Sample>;
    fn read_bulk(&mut self, deadline: f64) -> sranipal_usb::Result<Option<Vec<u8>>>;
}

impl<K: Kernel> StreamTransport for Device<K> {
    fn sample_clock(&mut self, method: ClockMethod, deadline: f64) -> sranipal_usb::Result<Sample> {
        self.clock_sample(method, deadline)
    }

    fn read_bulk(&mut self, deadline: f64) -> sranipal_usb::Result<Option<Vec<u8>>> {
        self.read(deadline, None)
    }
}

/// The SDK host retains the queue across turns, including turns spent only
/// polling. An abandoned token is dropped before another exchange is attempted.
pub trait ClockRequests {
    fn take(&mut self) -> Option<u64>;
    fn is_waiting(&self, token: u64) -> bool;
    fn complete(&mut self, result: Completion);
}

#[derive(Debug, Default)]
pub struct Turn {
    /// A new bulk transfer was read. An already-decoded startup batch may
    /// produce sequences or control replies without another read.
    pub polled: bool,
    /// The session dispatcher requested an orderly end to this generation.
    pub closed: bool,
    pub clock_outcome: Option<Outcome>,
    pub sequences: Vec<i32>,
    pub controls: Vec<Packet>,
}

#[derive(Debug)]
pub enum DriverError {
    Usb(UsbError),
    Shutdown(crate::eye_shutdown::ShutdownError),
    Runtime(Error),
    Cleanup { cause: Box<Self>, cleanup: Error },
}

impl fmt::Display for DriverError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Usb(e) => write!(f, "eye USB {:?} (errno {})", e.kind, e.errno),
            Self::Shutdown(e) => e.fmt(f),
            Self::Runtime(e) => e.fmt(f),
            Self::Cleanup { cause, cleanup } => write!(f, "{cause}; closing eye output: {cleanup}"),
        }
    }
}

impl std::error::Error for DriverError {}

impl From<Error> for DriverError {
    fn from(value: Error) -> Self {
        Self::Runtime(value)
    }
}

impl From<UsbError> for DriverError {
    fn from(value: UsbError) -> Self {
        Self::Usb(value)
    }
}

pub struct EyeDriver {
    stream: EyeStream,
    method: ClockMethod,
    interval: f64,
    attempt_limit: u32,
    schedule: Schedule,
    poll_due: bool,
    startup_packets: Vec<Packet>,
    state: State,
}

#[derive(PartialEq, Eq)]
enum State {
    Streaming,
    Stopping,
    Closed,
    Failed,
}

type ControlHandler<'a, T> =
    &'a mut dyn FnMut(&mut T, &Packet, &mut dyn FnMut() -> Result<u64>) -> Result<Dispatch>;

fn seconds(ns: u64) -> f64 {
    ns as f64 / 1_000_000_000.
}

impl EyeDriver {
    pub fn new(
        stream: EyeStream,
        method: ClockMethod,
        interval: f64,
        attempt_limit: u32,
    ) -> Result<Self> {
        Self::from_startup(stream, method, interval, attempt_limit, Vec::new())
    }

    /// Carry across complete packets following the final subscription ACK.
    /// The first stream turn samples the clock before consuming this batch.
    /// The USB framer inside `stream` retains any incomplete following packet.
    pub fn from_startup(
        stream: EyeStream,
        method: ClockMethod,
        interval: f64,
        attempt_limit: u32,
        startup_packets: Vec<Packet>,
    ) -> Result<Self> {
        if !interval.is_finite() || interval <= 0. || !(1..=999).contains(&attempt_limit) {
            return Err(Error::Invalid("invalid eye-stream clock scheduling policy"));
        }
        Ok(Self {
            stream,
            method,
            interval,
            attempt_limit,
            schedule: Schedule::default(),
            poll_due: false,
            startup_packets,
            state: State::Streaming,
        })
    }

    pub fn stream(&self) -> &EyeStream {
        &self.stream
    }

    pub(crate) fn enable_hosted(&mut self) -> Result<()> {
        let images = self.stream.pipeline.association != super::Association::WearableOnly;
        self.stream.input.output.announce_streaming(images)
    }

    pub(crate) fn service_parameters(
        &mut self,
        server: &mut crate::eye_parameters::Server,
    ) -> std::io::Result<()> {
        let input = &mut self.stream.input;
        self.stream.pipeline.service_parameters(
            server,
            &mut input.gaze,
            &input.events,
            &mut input.output,
        )
    }

    pub fn set_gaze_sensitivity(&mut self, value: f64) -> Result<()> {
        if self.state != State::Streaming {
            return Err(Error::Closed);
        }
        self.stream.set_gaze_sensitivity(value)
    }

    /// Process at most one exchange and one bulk read. A clock exchange that
    /// consumes the deadline leaves the next turn free for bulk input.
    pub fn step(
        &mut self,
        source: &mut impl StreamTransport,
        now_ns: &mut impl FnMut() -> Result<u64>,
        deadline_ns: u64,
        requests: Option<&mut dyn ClockRequests>,
    ) -> std::result::Result<Turn, DriverError> {
        self.run_turn(source, now_ns, deadline_ns, requests, None)
    }

    /// Deliver host-owned packets in wire order before publishing the read's
    /// tracking events. The caller can use its borrowed transport to advance its
    /// existing session. Terminal replies retire this generation and suppress
    /// every tracking event in this read, including events before the reply.
    pub fn step_with_dispatch<T: StreamTransport>(
        &mut self,
        source: &mut T,
        now_ns: &mut impl FnMut() -> Result<u64>,
        deadline_ns: u64,
        requests: Option<&mut dyn ClockRequests>,
        mut dispatch: impl FnMut(&mut T, &Packet) -> Result<Dispatch>,
    ) -> std::result::Result<Turn, DriverError> {
        self.run_turn(
            source,
            now_ns,
            deadline_ns,
            requests,
            Some(&mut |source, packet, _clock| dispatch(source, packet)),
        )
    }

    /// Sample the same monotonic clock as the acquisition loop when a control
    /// packet arrives, before publishing measurements in that USB transfer.
    pub(crate) fn step_with_timed_dispatch<T: StreamTransport>(
        &mut self,
        source: &mut T,
        now_ns: &mut impl FnMut() -> Result<u64>,
        deadline_ns: u64,
        requests: Option<&mut dyn ClockRequests>,
        mut dispatch: impl FnMut(&Packet, u64) -> Result<Dispatch>,
    ) -> std::result::Result<Turn, DriverError> {
        self.run_turn(
            source,
            now_ns,
            deadline_ns,
            requests,
            Some(&mut |_, packet, clock| dispatch(packet, clock()?)),
        )
    }

    fn run_turn<T: StreamTransport>(
        &mut self,
        source: &mut T,
        now_ns: &mut impl FnMut() -> Result<u64>,
        deadline_ns: u64,
        mut requests: Option<&mut dyn ClockRequests>,
        dispatch: Option<ControlHandler<'_, T>>,
    ) -> std::result::Result<Turn, DriverError> {
        if self.state != State::Streaming {
            return Err(Error::Closed.into());
        }
        let result = self.step_active(source, now_ns, deadline_ns, &mut requests, dispatch);
        if result.as_ref().is_ok_and(|turn| !turn.closed) {
            return result;
        }
        if let Some(host) = requests {
            self.retire_clock_request(host);
        }
        let cleanup = self.close();
        match result {
            Ok(turn) => {
                cleanup?;
                Ok(turn)
            }
            Err(cause) => {
                if !matches!(&cause, DriverError::Usb(e) if e.kind == Kind::Disconnected) {
                    self.state = State::Failed;
                }
                match cleanup {
                    Ok(()) => Err(cause),
                    Err(cleanup) => Err(DriverError::Cleanup {
                        cause: Box::new(cause),
                        cleanup,
                    }),
                }
            }
        }
    }

    fn step_active<T: StreamTransport>(
        &mut self,
        source: &mut T,
        now_ns: &mut impl FnMut() -> Result<u64>,
        deadline_ns: u64,
        requests: &mut Option<&mut dyn ClockRequests>,
        dispatch: Option<ControlHandler<'_, T>>,
    ) -> std::result::Result<Turn, DriverError> {
        let mut turn = Turn::default();
        let now = seconds(now_ns()?);
        let deadline = seconds(deadline_ns);
        let action = pump_action(true, self.poll_due, now, deadline)
            .map_err(|_| Error::Invalid("invalid eye stream deadline"))?;
        if action == PumpAction::Wait {
            return Ok(turn);
        }
        if action == PumpAction::Sync {
            let token = requests.as_mut().and_then(|host| host.take());
            let pending = token.or_else(|| self.schedule.pending.map(|p| p.token));
            let waiting =
                pending.is_some_and(|t| requests.as_ref().is_some_and(|h| h.is_waiting(t)));
            if self
                .schedule
                .begin(now, token, waiting)
                .map_err(|_| Error::Invalid("invalid eye clock request"))?
            {
                let outcome = match source.sample_clock(self.method, deadline) {
                    Ok(sample) => {
                        if self.stream.update_clock(sample)? {
                            Outcome::Accepted
                        } else {
                            Outcome::Slow
                        }
                    }
                    Err(e)
                        if matches!(
                            (self.method, e.kind),
                            (ClockMethod::Ctrl1, Kind::Deadline)
                                | (ClockMethod::Legacy, Kind::LegacyNotSubmitted)
                        ) =>
                    {
                        Outcome::NotSubmitted
                    }
                    Err(e)
                        if self.method == ClockMethod::Ctrl1
                            && e.kind == Kind::Io
                            && e.errno == libc::ETIMEDOUT =>
                    {
                        Outcome::NoSample
                    }
                    Err(e) => return Err(e.into()),
                };
                let finish = if outcome == Outcome::NotSubmitted {
                    now
                } else {
                    seconds(now_ns()?)
                };
                let completion = self
                    .schedule
                    .finish(outcome, finish, self.interval, self.attempt_limit)
                    .map_err(|_| Error::Invalid("invalid eye clock schedule"))?;
                if let (Some(done), Some(host)) = (completion, requests.as_mut()) {
                    host.complete(done);
                }
                turn.clock_outcome = Some(outcome);
            }
            self.poll_due = true;
        }
        let packets = if self.startup_packets.is_empty() {
            if now_ns()? >= deadline_ns {
                return Ok(turn);
            }
            let bytes = source.read_bulk(deadline)?;
            turn.polled = true;
            match bytes {
                Some(bytes) => self.stream.frame_input(&bytes)?,
                None => Vec::new(),
            }
        } else {
            // Startup already completed this read. Even if the initial clock
            // exchange used the last of this turn, process its measurements.
            std::mem::take(&mut self.startup_packets)
        };
        self.poll_due = false;
        if !packets.is_empty() {
            let batch = match dispatch {
                Some(handler) => self
                    .stream
                    .submit(packets, now_ns, |p, clock| handler(source, &p, clock))?,
                None => self.stream.feed_packets_with_clock(packets, now_ns)?,
            };
            turn.closed = batch.closed;
            turn.controls = batch.controls;
            turn.sequences = batch.sequences;
        }
        Ok(turn)
    }

    /// End acquisition and invalidate this producer's SDK frame. The caller
    /// may use `start_shutdown` for acknowledged bus teardown.
    pub fn close(&mut self) -> Result<()> {
        match self.state {
            State::Closed => return Ok(()),
            State::Failed => return Err(Error::Invalid("eye stream already failed")),
            State::Stopping => return Err(Error::Invalid("acknowledged eye shutdown in progress")),
            State::Streaming => {}
        }
        self.state = State::Failed;
        self.startup_packets.clear();
        self.stream.close()?;
        self.state = State::Closed;
        Ok(())
    }

    /// Release a clock request taken by the driver before explicit close or
    /// finish. The host closes its queue to wake callers that have not yet been
    /// handed to the driver. No extra USB exchange is scheduled.
    pub fn retire_clock_request(&mut self, host: &mut dyn ClockRequests) {
        if let Some(request) = self.schedule.pending.take() {
            if host.is_waiting(request.token) {
                host.complete(Completion {
                    token: request.token,
                    status: 13,
                });
            }
        }
    }

    /// At an intentional end of input, also report an incomplete last packet.
    pub fn finish(&mut self) -> Result<()> {
        if self.state != State::Streaming {
            return Err(Error::Closed);
        }
        self.state = State::Failed;
        if !self.startup_packets.is_empty() {
            self.startup_packets.clear();
            self.stream.close()?;
            return Err(Error::Invalid(
                "eye stream ended with unread startup packets",
            ));
        }
        self.stream.finish()?;
        self.state = State::Closed;
        Ok(())
    }

    /// Preserve the predictor histories after clean retirement. Reattachment
    /// and device identity verification belong to the existing session owner.
    /// A failed teardown or ambiguous clock transfer cannot be resumed here.
    pub fn into_closed_stream(self) -> Result<EyeStream> {
        if self.state != State::Closed {
            return Err(Error::Invalid("eye stream was not cleanly retired"));
        }
        Ok(self.stream)
    }
}

#[cfg(test)]
mod tests;
