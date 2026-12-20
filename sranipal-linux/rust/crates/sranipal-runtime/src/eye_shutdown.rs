//! Acknowledged teardown of an established eye session, using its existing
//! request identities and partially filled input framer.
pub use crate::eye_link::SessionTransport as ShutdownTransport;
use crate::{
    eye_link::{send_request, RequestError, RequestTiming},
    Error as RuntimeError,
};
use sranipal_core::{
    control,
    wire::{
        self,
        broker::{self, Acceptance, Broker, Pending},
        Framer, Mode,
    },
};
use sranipal_usb::Error as UsbError;
use std::fmt;

const UNSUBSCRIBE: u32 = 1230;

#[derive(Debug)]
pub enum ShutdownError {
    Invalid(&'static str),
    Broker(broker::Error),
    Command(control::Error),
    Framing(wire::Error),
    Clock(RuntimeError),
    Usb(UsbError),
    ShortWrite {
        expected: usize,
        written: usize,
    },
    Timeout {
        identity: u32,
        stream: u32,
    },
    Deadline,
    Rejected {
        identity: u32,
        stream: u32,
        status: u32,
    },
    UnexpectedPayload {
        identity: u32,
        stream: u32,
    },
}

impl fmt::Display for ShutdownError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(why) => f.write_str(why),
            Self::Broker(e) => write!(f, "eye shutdown request broker: {e:?}"),
            Self::Command(e) => write!(f, "encoding unsubscribe: {e:?}"),
            Self::Framing(e) => write!(f, "eye shutdown framing: {e:?}"),
            Self::Clock(e) => write!(f, "eye shutdown clock: {e}"),
            Self::Usb(e) if e.kind == sranipal_usb::Kind::PartialWrite => {
                write!(f, "incomplete USB unsubscribe write (errno {}); device outcome unknown", e.errno)
            }
            Self::Usb(e) => write!(f, "eye shutdown USB {:?} (errno {})", e.kind, e.errno),
            Self::ShortWrite { expected, written } => write!(f, "unsubscribe write returned {written} of {expected} bytes; device outcome unknown"),
            Self::Timeout { identity, stream } => write!(f, "unsubscribe request {identity}, stream {stream:#x} timed out; device outcome unknown"),
            Self::Deadline => f.write_str("eye shutdown deadline expired"),
            Self::Rejected { identity, stream, status } => write!(f, "device rejected unsubscribe request {identity}, stream {stream:#x}, status {status:#x}"),
            Self::UnexpectedPayload { identity, stream } => write!(f, "unexpected data in unsubscribe reply {identity}, stream {stream:#x}"),
        }
    }
}
impl std::error::Error for ShutdownError {}

type Result<T> = std::result::Result<T, ShutdownError>;

#[derive(Clone, Copy)]
enum State {
    Ready,
    Waiting(Pending),
    Closed,
    Failed,
}

fn seconds(ns: u64) -> f64 {
    ns as f64 / 1_000_000_000.
}

pub(crate) fn compatible_modes(incoming: Mode, outgoing: Mode) -> bool {
    incoming == outgoing
        || matches!(
            (incoming, outgoing),
            (Mode::ExcludesPrefix, Mode::Total) | (Mode::Total, Mode::ExcludesPrefix)
        )
}

// EyeDriver's stopping handle owns cleanup if a caller abandons the exchange.
pub(crate) struct EyeShutdown<'a> {
    broker: &'a mut Broker,
    streams: Vec<u32>,
    outgoing: Mode,
    timeout: f64,
    hard_deadline: f64,
    state: State,
}

impl<'a> EyeShutdown<'a> {
    /// The session owner must have quiesced calibration/device controls. A
    /// declined handoff preserves the broker, subscriptions and transport.
    /// `active` is the successful subscription order, excluding denied streams.
    pub fn new(
        broker: &'a mut Broker,
        active: &[u32],
        outgoing: Mode,
        request_timeout: f64,
        hard_deadline_ns: u64,
    ) -> Result<Self> {
        if broker.info().2 != 0 {
            return Err(ShutdownError::Invalid("eye control request is pending"));
        }
        if !request_timeout.is_finite() || request_timeout <= 0. {
            return Err(ShutdownError::Invalid(
                "invalid eye shutdown request timeout",
            ));
        }
        if matches!(outgoing, Mode::Platform(channel) if channel >= 12) {
            return Err(ShutdownError::Invalid("invalid eye shutdown channel"));
        }
        if active.is_empty() || active.len() > 4 {
            return Err(ShutdownError::Invalid("invalid active eye stream count"));
        }
        for (index, stream) in active.iter().enumerate() {
            control::command_payload(UNSUBSCRIBE, &stream.to_le_bytes())
                .map_err(ShutdownError::Command)?;
            if active[..index].contains(stream) {
                return Err(ShutdownError::Invalid("duplicate active eye stream"));
            }
        }
        broker
            .next_identity()
            .map_err(ShutdownError::Broker)?
            .checked_add((active.len() - 1) as u32)
            .ok_or(ShutdownError::Broker(broker::Error::Exhausted))?;
        Ok(Self {
            broker,
            streams: active.to_vec(),
            outgoing,
            timeout: request_timeout,
            hard_deadline: seconds(hard_deadline_ns),
            state: State::Ready,
        })
    }

    pub fn remaining(&self) -> &[u32] {
        &self.streams
    }

    /// A failed start retires this link, including on an ambiguous write.
    pub fn begin(&mut self, source: &mut impl ShutdownTransport, now: f64) -> Result<()> {
        if !matches!(self.state, State::Ready) {
            return Err(ShutdownError::Invalid("eye shutdown already started"));
        }
        let result = self.send_next(source, now);
        if result.is_err() {
            self.abort(source);
        }
        result
    }

    fn send_next(&mut self, source: &mut impl ShutdownTransport, now: f64) -> Result<()> {
        if !now.is_finite() || now < 0. {
            return Err(ShutdownError::Invalid("invalid eye shutdown clock"));
        }
        if now >= self.hard_deadline {
            return Err(ShutdownError::Deadline);
        }
        let stream = self.streams.last().expect("one request per active stream");
        let payload = control::command_payload(UNSUBSCRIBE, &stream.to_le_bytes())
            .map_err(ShutdownError::Command)?;
        let pending = send_request(
            source,
            self.broker,
            self.outgoing,
            UNSUBSCRIBE,
            payload,
            RequestTiming {
                now,
                timeout: self.timeout,
                deadline: self.hard_deadline,
            },
        )
        .map_err(|error| match error {
            RequestError::Broker(e) => ShutdownError::Broker(e),
            RequestError::Framing(e) => ShutdownError::Framing(e),
            RequestError::Usb(e) => ShutdownError::Usb(e),
            RequestError::ShortWrite { expected, written } => {
                ShutdownError::ShortWrite { expected, written }
            }
        })?;
        self.state = State::Waiting(pending);
        Ok(())
    }

    /// Advance by at most one read. A short poll deadline yields while the
    /// request remains live. Both the per-request and total deadlines are
    /// terminal, including when a late reply arrives on that read.
    pub fn poll(
        &mut self,
        source: &mut impl ShutdownTransport,
        framer: &mut Framer,
        now_ns: &mut impl FnMut() -> crate::Result<u64>,
        deadline_ns: u64,
    ) -> Result<bool> {
        let pending = match self.state {
            State::Waiting(p) => p,
            State::Closed => return Ok(true),
            _ => {
                return Err(ShutdownError::Invalid(
                    "eye shutdown is not waiting for a reply",
                ))
            }
        };
        let result = self.poll_waiting(source, framer, now_ns, seconds(deadline_ns), pending);
        if result.is_err() {
            self.abort(source);
        }
        result
    }

    fn check_deadline(&self, pending: Pending, now: f64) -> Result<()> {
        if now >= self.hard_deadline {
            return Err(ShutdownError::Deadline);
        }
        if now >= pending.deadline {
            return Err(ShutdownError::Timeout {
                identity: pending.identity,
                stream: *self.streams.last().unwrap(),
            });
        }
        Ok(())
    }

    fn poll_waiting(
        &mut self,
        source: &mut impl ShutdownTransport,
        framer: &mut Framer,
        now_ns: &mut impl FnMut() -> crate::Result<u64>,
        turn_deadline: f64,
        pending: Pending,
    ) -> Result<bool> {
        if !compatible_modes(framer.mode(), self.outgoing) {
            return Err(ShutdownError::Invalid(
                "eye shutdown input and output profiles differ",
            ));
        }
        let now = seconds(now_ns().map_err(ShutdownError::Clock)?);
        self.check_deadline(pending, now)?;
        if now >= turn_deadline {
            return Ok(false);
        }
        let read_deadline = turn_deadline.min(pending.deadline).min(self.hard_deadline);
        let data = source
            .read_bulk(read_deadline)
            .map_err(ShutdownError::Usb)?;
        let packets = framer
            .feed(data.as_deref().unwrap_or_default())
            .map_err(ShutdownError::Framing)?;
        let now = seconds(now_ns().map_err(ShutdownError::Clock)?);
        self.check_deadline(pending, now)?;

        // The link classifies a complete read against requests pending at its
        // arrival. A reply coalesced with this ACK cannot acknowledge the next
        // command, which has yet to be written.
        for packet in packets {
            let [kind, identity, _, opcode, status] = packet.message.words;
            if kind != 0x52 {
                continue;
            }
            match self
                .broker
                .accept(identity, opcode, now)
                .map_err(ShutdownError::Broker)?
            {
                Acceptance::Unrelated => continue,
                Acceptance::Expired(_) => {
                    return Err(ShutdownError::Timeout {
                        identity,
                        stream: *self.streams.last().unwrap(),
                    })
                }
                Acceptance::Accepted(_) => {}
            }
            let stream = *self.streams.last().unwrap();
            if status != 0 {
                return Err(ShutdownError::Rejected {
                    identity,
                    stream,
                    status,
                });
            }
            if !packet.message.payload.is_empty() {
                return Err(ShutdownError::UnexpectedPayload { identity, stream });
            }
            self.streams.pop();
            if !self.streams.is_empty() {
                self.send_next(source, now)?;
                return Ok(false);
            }
            if let Mode::Platform(channel) = self.outgoing {
                source
                    .close_channel(channel, (now + self.timeout).min(self.hard_deadline))
                    .map_err(ShutdownError::Usb)?;
            }
            self.broker.disconnect().map_err(ShutdownError::Broker)?;
            source.close();
            self.state = State::Closed;
            return Ok(true);
        }
        Ok(false)
    }

    /// Release the transport without sending further commands. Idempotent on
    /// failed, explicitly aborted and successfully acknowledged sessions.
    pub fn abort(&mut self, source: &mut impl ShutdownTransport) {
        if !matches!(self.state, State::Failed | State::Closed) {
            self.state = State::Failed;
            let _ = self.broker.disconnect();
            source.close();
        }
    }
}

#[cfg(test)]
mod tests;
