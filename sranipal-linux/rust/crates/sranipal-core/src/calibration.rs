//! Host-side calibration transactions. The caller owns transport, protocol
//! negotiation and the monotonic clock. Sending a command alone never confirms
//! its effect on the device.
pub mod profile;
#[cfg(target_os = "linux")]
pub mod profile_file;
pub mod status;

use crate::control;
use std::fmt;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum State {
    Idle = 0,
    Active = 1,
    Waiting = 2,
    Uncertain = 3,
    Disconnected = 4,
}

impl State {
    fn name(self) -> &'static str {
        match self {
            Self::Idle => "idle",
            Self::Active => "active",
            Self::Waiting => "waiting",
            Self::Uncertain => "uncertain",
            Self::Disconnected => "disconnected",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum Operation {
    Start = 1,
    Stop = 2,
    Collect = 3,
    Discard = 4,
    Compute = 5,
    Retrieve = 6,
    RetrieveChangedProfile = 7,
    Apply = 8,
    Clear = 9,
    SetLensConfiguration = 10,
}

impl TryFrom<u32> for Operation {
    type Error = Error;

    fn try_from(value: u32) -> Result<Self, Error> {
        Ok(match value {
            1 => Self::Start,
            2 => Self::Stop,
            3 => Self::Collect,
            4 => Self::Discard,
            5 => Self::Compute,
            6 => Self::Retrieve,
            7 => Self::RetrieveChangedProfile,
            8 => Self::Apply,
            9 => Self::Clear,
            10 => Self::SetLensConfiguration,
            _ => return Err(Error::InvalidCommand),
        })
    }
}

impl Operation {
    fn name(self) -> &'static str {
        match self {
            Self::Start => "start",
            Self::Stop => "stop",
            Self::Collect => "collect",
            Self::Discard => "discard",
            Self::Compute => "compute",
            Self::Retrieve => "retrieve",
            Self::RetrieveChangedProfile => "retrieve_changed_profile",
            Self::Apply => "apply",
            Self::Clear => "clear",
            Self::SetLensConfiguration => "set_lens_configuration",
        }
    }

    fn available_in(self, state: State) -> bool {
        match self {
            Self::Start | Self::Apply | Self::Retrieve | Self::SetLensConfiguration => {
                state == State::Idle
            }
            Self::RetrieveChangedProfile => matches!(state, State::Idle | State::Active),
            Self::Stop | Self::Collect | Self::Discard | Self::Compute | Self::Clear => {
                state == State::Active
            }
        }
    }

    fn accepts_opcode(self, opcode: u32) -> bool {
        match self {
            Self::Start => opcode == 1010,
            Self::Stop => opcode == 1020,
            Self::Collect => matches!(opcode, 1030..=1032),
            Self::Discard => matches!(opcode, 1080 | 1081),
            Self::Compute => matches!(opcode, 1070 | 1071),
            Self::Retrieve | Self::RetrieveChangedProfile => opcode == 1100,
            Self::Apply => opcode == 1110,
            Self::Clear => opcode == 1060,
            Self::SetLensConfiguration => opcode == 1470,
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum Error {
    InvalidTimeout,
    InvalidTime,
    InvalidCommand,
    Unavailable(Operation, State),
    NoPending,
    Unrelated,
    Expired,
    InvalidBody(control::Error),
    InvalidRead(String),
    FailedRead(String),
    NoMatchingReply,
    ReconcilePending,
}

impl fmt::Display for Error {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(match self {
            Self::InvalidTimeout => "Timeout must be finite and positive",
            Self::InvalidTime => "Invalid monotonic clock value or deadline",
            Self::InvalidCommand => "Invalid calibration command",
            Self::Unavailable(operation, state) => {
                return write!(
                    formatter,
                    "{} unavailable in state {}",
                    operation.name(),
                    state.name()
                )
            }
            Self::NoPending => "No calibration request is pending",
            Self::Unrelated => "Unrelated or stale calibration response",
            Self::Expired => "Calibration response arrived after its deadline",
            Self::InvalidBody(control::Error::Truncated) => "Truncated typed value",
            Self::InvalidBody(control::Error::Type) => "Unexpected typed value or length",
            Self::InvalidBody(control::Error::Trailing) => "Trailing control payload bytes",
            Self::InvalidBody(control::Error::Bounds) => "Invalid calibration response body",
            Self::InvalidBody(_) => "Unsupported calibration response format",
            Self::InvalidRead(detail) | Self::FailedRead(detail) => detail,
            Self::NoMatchingReply => "Calibration transaction ended without its matching response",
            Self::ReconcilePending => "Cannot reconcile a pending transaction",
        })
    }
}

impl std::error::Error for Error {}

#[derive(Debug, PartialEq)]
pub struct Pending {
    pub operation: Operation,
    pub previous_state: State,
    pub deadline: f64,
    pub message_id: u32,
    pub opcode: u32,
    pub payload: Vec<u8>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct Reply {
    pub message_id: u32,
    pub opcode: u32,
    pub status: u32,
    pub payload: Vec<u8>,
}

impl Reply {
    pub fn stop_reported_inactive(&self) -> bool {
        self.opcode == 1020
            && self.status == status::PROTOCOL_STATE_ERROR
            && self.payload.is_empty()
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum Outcome {
    Ack,
    PerEye(u32),
    Blob(Vec<u8>),
    DeviceError(u32),
}

impl Outcome {
    /// SRanipal's projection of an opaque device result for opcodes 1032/1071.
    pub fn platform_per_eye_result(&self) -> Option<u32> {
        match self {
            Self::PerEye(value @ (1 | 2)) => Some(*value),
            Self::PerEye(_) => Some(3),
            _ => None,
        }
    }

    fn decode(opcode: u32, status: u32, payload: &[u8]) -> Result<Self, Error> {
        if payload.len() > control::MAX_PAYLOAD {
            return Err(Error::InvalidBody(control::Error::Bounds));
        }
        if status != 0 {
            return Ok(Self::DeviceError(status));
        }
        let data = control::decode_reply(opcode, 0, payload).map_err(Error::InvalidBody)?;
        Ok(match opcode {
            1100 => Self::Blob(data),
            1032 | 1071 => {
                let bytes = data
                    .as_slice()
                    .try_into()
                    .map_err(|_| Error::InvalidBody(control::Error::Type))?;
                Self::PerEye(u32::from_le_bytes(bytes))
            }
            _ => Self::Ack,
        })
    }
}

#[derive(Debug, PartialEq, Eq)]
pub struct FailedRead {
    pub message_id: u32,
    pub opcode: u32,
    pub detail: String,
}

#[derive(Debug)]
pub struct Session {
    timeout: f64,
    state: State,
    next_id: u32,
    generation: u64,
    pending: Option<Pending>,
    completed: Option<(Reply, Outcome)>,
    failed_read: Option<FailedRead>,
}

impl Session {
    pub fn new(timeout: f64) -> Result<Self, Error> {
        if !timeout.is_finite() || timeout <= 0.0 {
            return Err(Error::InvalidTimeout);
        }
        Ok(Self {
            timeout,
            state: State::Idle,
            next_id: 1,
            generation: 0,
            pending: None,
            completed: None,
            failed_read: None,
        })
    }

    pub fn state(&self) -> State {
        self.state
    }
    pub fn next_id(&self) -> u32 {
        self.next_id
    }
    pub fn generation(&self) -> u64 {
        self.generation
    }
    pub fn pending(&self) -> Option<&Pending> {
        self.pending.as_ref()
    }
    pub fn last_reply(&self) -> Option<&Reply> {
        self.completed.as_ref().map(|pair| &pair.0)
    }
    pub fn last_result(&self) -> Option<&Outcome> {
        self.completed.as_ref().map(|pair| &pair.1)
    }
    pub fn failed_read(&self) -> Option<&FailedRead> {
        self.failed_read.as_ref()
    }

    pub fn check(&self, operation: Operation) -> Result<(), Error> {
        if !operation.available_in(self.state) {
            return Err(Error::Unavailable(operation, self.state));
        }
        Ok(())
    }

    /// Register a request after the caller has built its wire payload with
    /// `control::command_payload` and checked the negotiated protocol version.
    /// External request IDs share the transport's namespace and leave the
    /// session's own allocator unchanged.
    pub fn begin(
        &mut self,
        operation: Operation,
        opcode: u32,
        message_id: Option<u32>,
        payload: &[u8],
        now: f64,
    ) -> Result<(), Error> {
        self.check(operation)?;
        if !operation.accepts_opcode(opcode)
            || message_id == Some(0)
            || payload.len() > control::MAX_PAYLOAD
        {
            return Err(Error::InvalidCommand);
        }
        let deadline = now + self.timeout;
        if !deadline.is_finite() {
            return Err(Error::InvalidTime);
        }
        let id = message_id.unwrap_or(self.next_id);
        self.pending = Some(Pending {
            operation,
            previous_state: self.state,
            message_id: id,
            opcode,
            deadline,
            payload: payload.to_vec(),
        });
        if message_id.is_none() {
            self.next_id = id.checked_add(1).unwrap_or(1);
        }
        self.failed_read = None;
        self.state = State::Waiting;
        Ok(())
    }

    pub fn accept(
        &mut self,
        message_id: u32,
        opcode: u32,
        status: u32,
        payload: &[u8],
        now: f64,
    ) -> Result<bool, Error> {
        let pending = self.pending.as_ref().ok_or(Error::NoPending)?;
        if (pending.message_id, pending.opcode) != (message_id, opcode) {
            return Err(Error::Unrelated);
        }
        if !now.is_finite() {
            return Err(Error::InvalidTime);
        }
        let previous_state = pending.previous_state;
        let operation = pending.operation;
        if self.expire(now) {
            return Err(Error::Expired);
        }
        let outcome = match Outcome::decode(opcode, status, payload) {
            Err(error) if opcode == 1100 => {
                let detail = format!("Unusable calibration profile response: {error}");
                self.transport_failed(&detail);
                return Err(Error::InvalidRead(detail));
            }
            other => other?,
        };
        let reply = Reply {
            message_id,
            opcode,
            status,
            payload: payload.to_vec(),
        };
        self.state = match (operation, status) {
            (Operation::Start, 0) => State::Active,
            (Operation::Stop, 0) => State::Idle,
            (Operation::Stop, _) if reply.stop_reported_inactive() => State::Idle,
            _ => previous_state,
        };
        self.pending = None;
        self.completed = Some((reply, outcome));
        Ok(status == 0)
    }

    /// None denotes only the specified in-flight request. A superseded or
    /// abandoned request must wake its waiter with a terminal error.
    pub fn reply_for(&self, message_id: u32, opcode: u32) -> Result<Option<&Reply>, Error> {
        let expected = (message_id, opcode);
        if let Some(failure) = &self.failed_read {
            if (failure.message_id, failure.opcode) == expected {
                return Err(Error::FailedRead(failure.detail.clone()));
            }
        }
        if let Some(pending) = &self.pending {
            if (pending.message_id, pending.opcode) == expected {
                return Ok(None);
            }
        } else if matches!(self.state, State::Idle | State::Active) {
            if let Some(reply) = self.last_reply() {
                if (reply.message_id, reply.opcode) == expected {
                    return Ok(Some(reply));
                }
            }
        }
        Err(Error::NoMatchingReply)
    }

    pub fn expire(&mut self, now: f64) -> bool {
        if self
            .pending
            .as_ref()
            .is_some_and(|pending| now >= pending.deadline)
        {
            self.transport_failed("Calibration profile retrieval timed out");
            true
        } else {
            false
        }
    }

    pub fn transport_failed(&mut self, detail: &str) {
        if let Some(pending) = self.pending.take() {
            if pending.opcode == 1100 {
                // A read cannot change the tracker's calibration state.
                self.state = pending.previous_state;
                self.completed = None;
                self.failed_read = Some(FailedRead {
                    message_id: pending.message_id,
                    opcode: pending.opcode,
                    detail: detail.to_owned(),
                });
                return;
            }
        }
        self.state = State::Uncertain;
    }

    pub fn disconnect(&mut self) {
        self.pending = None;
        self.completed = None;
        self.failed_read = None;
        self.state = State::Disconnected;
        self.generation = self.generation.saturating_add(1);
    }

    pub fn reconcile(&mut self, device_calibration_active: bool) -> Result<(), Error> {
        if self.pending.is_some() {
            return Err(Error::ReconcilePending);
        }
        self.state = if device_calibration_active {
            State::Active
        } else {
            State::Idle
        };
        Ok(())
    }
}

#[cfg(test)]
mod tests;
