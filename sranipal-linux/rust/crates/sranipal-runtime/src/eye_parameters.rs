//! Linux SDK eye parameters. The producer acknowledges changes between tracking
//! turns on the same thread that advances the camera and prediction histories.
mod client;
pub mod timesync;
use crate::local_endpoint::{same_user, Endpoint};
use crate::module_registry::ModuleState;
pub(crate) use client::exchange_until;
pub use client::{exchange, get_calibration_needed};
use sranipal_core::eye::Version;
use std::{
    io::{self, Read, Write},
    os::{
        fd::AsRawFd,
        unix::net::{UnixListener, UnixStream},
    },
    path::Path,
    time::{Duration, Instant},
};

pub(crate) const NAME: &str = "eye-parameters.sock";
const MAGIC: &[u8; 8] = b"SRPARAM1";
const TIMEOUT: Duration = Duration::from_millis(500);
const MAX_CLIENTS: usize = 8;
const INVALID: i32 = 1;
const NO_DATA: i32 = 13;
type ParameterResult = Result<f64, i32>;

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Request {
    Get,
    Set(f64),
    CalibrationNeeded,
    Predictor(Version, PredictorCommand),
    Hosted(Version, HostedState),
    HostedCamera(HostedState),
    HostedCameraGet,
    HostedCameraSet(f64),
    RestoreHostedCamera { value: f64, explicit: bool },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PredictorCommand {
    SetBypass(bool),
    Reset,
    Reinitialize,
}

/// The registry sends the complete effective state after a transition. The
/// generation identifies one SDK module lifetime across USB reconnects.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct HostedState {
    pub generation: u64,
    pub state: Option<ModuleState>,
    pub camera_running: bool,
    pub linked: bool,
}

impl HostedState {
    pub const MAX_GENERATION: u64 = (1 << 48) - 1;

    fn encode(self) -> Option<f64> {
        if self.generation > Self::MAX_GENERATION || (self.generation == 0 && self.state.is_some())
        {
            return None;
        }
        let state = self.state.map_or(5, |state| state as u64);
        let word = self.generation << 5
            | u64::from(self.linked) << 4
            | u64::from(self.camera_running) << 3
            | state;
        Some(word as f64)
    }

    fn decode(value: f64) -> Option<Self> {
        if !value.is_finite()
            || !(0.0..=((1_u64 << 53) - 1) as f64).contains(&value)
            || value.fract() != 0.0
        {
            return None;
        }
        let word = value as u64;
        let state = match word & 7 {
            0 => Some(ModuleState::Created),
            1 => Some(ModuleState::Initialized),
            2 => Some(ModuleState::Running),
            3 => Some(ModuleState::Stopped),
            4 => Some(ModuleState::Released),
            5 => None,
            _ => return None,
        };
        if word >> 5 == 0 && state.is_some() {
            return None;
        }
        Some(Self {
            generation: word >> 5,
            state,
            camera_running: word & 8 != 0,
            linked: word & 16 != 0,
        })
    }

    pub(crate) fn acknowledgement(self) -> f64 {
        self.encode().expect("validated SDK module generation")
    }
}

// The reference rejects ordered out-of-range values. NaNs are valid bypass
// settings; their payload bits survive a set/get round trip.
fn supported(value: f64) -> bool {
    value.is_nan() || (0.0..=1.0).contains(&value)
}

impl Request {
    fn decode(bytes: &[u8; 20]) -> Result<Self, i32> {
        if &bytes[..8] != MAGIC {
            return Err(INVALID);
        }
        let operation = u32::from_le_bytes(bytes[8..12].try_into().unwrap());
        let value = f64::from_le_bytes(bytes[12..].try_into().unwrap());
        match operation {
            1 => Ok(Self::Get),
            2 if supported(value) => Ok(Self::Set(value)),
            3 => Ok(Self::CalibrationNeeded),
            12 => HostedState::decode(value)
                .filter(|state| !state.camera_running && !state.linked)
                .map(Self::HostedCamera)
                .ok_or(INVALID),
            13 if value == 0.0 => Ok(Self::HostedCameraGet),
            14 if supported(value) => Ok(Self::HostedCameraSet(value)),
            15 | 16 if supported(value) => Ok(Self::RestoreHostedCamera {
                value,
                explicit: operation == 16,
            }),
            10 | 11 => {
                let version = if operation == 10 {
                    Version::V1
                } else {
                    Version::V2
                };
                HostedState::decode(value)
                    .map(|state| Self::Hosted(version, state))
                    .ok_or(INVALID)
            }
            4..=9 => {
                let version = if operation % 2 == 0 {
                    Version::V1
                } else {
                    Version::V2
                };
                let command = match operation {
                    4 | 5 if value == 0.0 || value == 1.0 => {
                        PredictorCommand::SetBypass(value == 1.0)
                    }
                    6 | 7 if value == 0.0 => PredictorCommand::Reset,
                    8 | 9 if value == 0.0 => PredictorCommand::Reinitialize,
                    _ => return Err(INVALID),
                };
                Ok(Self::Predictor(version, command))
            }
            _ => Err(INVALID),
        }
    }

    fn valid_result(self, value: f64) -> bool {
        match self {
            Self::Hosted(_, state) | Self::HostedCamera(state) => state.encode() == Some(value),
            Self::HostedCameraSet(expected) => value.to_bits() == expected.to_bits(),
            Self::RestoreHostedCamera { .. } => value == 0.0 || value == 1.0,
            Self::CalibrationNeeded => value == 0.0 || value == 1.0,
            Self::Predictor(_, PredictorCommand::SetBypass(enabled)) => value == f64::from(enabled),
            Self::Predictor(_, _) => value == 0.0,
            _ => supported(value),
        }
    }

    fn encode(self) -> [u8; 20] {
        let (operation, value): (u32, f64) = match self {
            Self::Hosted(version, state) => (
                10 + u32::from(version == Version::V2),
                state.encode().unwrap_or(f64::NAN),
            ),
            Self::Get => (1, 0.0),
            Self::HostedCamera(state) => (12, state.encode().unwrap_or(f64::NAN)),
            Self::HostedCameraGet => (13, 0.0),
            Self::HostedCameraSet(value) => (14, value),
            Self::RestoreHostedCamera { value, explicit } => (15 + u32::from(explicit), value),
            Self::CalibrationNeeded => (3, 0.0),
            Self::Set(value) => (2, value),
            Self::Predictor(version, command) => {
                let (operation, value) = match command {
                    PredictorCommand::SetBypass(enabled) => (4, f64::from(enabled)),
                    PredictorCommand::Reset => (6, 0.0),
                    PredictorCommand::Reinitialize => (8, 0.0),
                };
                (operation + u32::from(version == Version::V2), value)
            }
        };
        let mut bytes = [0; 20];
        bytes[..8].copy_from_slice(MAGIC);
        bytes[8..12].copy_from_slice(&operation.to_le_bytes());
        bytes[12..].copy_from_slice(&value.to_le_bytes());
        bytes
    }
}

fn encode_result(result: ParameterResult) -> [u8; 12] {
    let (status, value) = match result {
        Ok(value) => (0_i32, value),
        Err(INVALID) => (INVALID, 0.0),
        _ => (NO_DATA, 0.0),
    };
    let mut bytes = [0; 12];
    bytes[..4].copy_from_slice(&status.to_le_bytes());
    bytes[4..].copy_from_slice(&value.to_le_bytes());
    bytes
}

struct Peer {
    token: u64,
    socket: UnixStream,
    deadline: Instant,
    request: [u8; 20],
    received: usize,
    reply: Option<[u8; 12]>,
    sent: usize,
}

impl Peer {
    fn new(socket: UnixStream, token: u64) -> io::Result<Self> {
        same_user(&socket)?;
        socket.set_nonblocking(true)?;
        Ok(Self {
            token,
            socket,
            deadline: Instant::now() + TIMEOUT,
            request: [0; 20],
            received: 0,
            reply: None,
            sent: 0,
        })
    }

    // A request can already be queued when a paused producer resumes and
    // accepts it. A fully disconnected client must not make a late change.
    // A write-half-closed client still expects its reply.
    fn disconnected(&self) -> bool {
        let mut fd = libc::pollfd {
            fd: self.socket.as_raw_fd(),
            events: 0,
            revents: 0,
        };
        (unsafe { libc::poll(&mut fd, 1, 0) }) > 0
            && fd.revents & (libc::POLLHUP | libc::POLLERR) != 0
    }

    fn advance(
        &mut self,
        handle: &mut impl FnMut(u64, &[u8; 20]) -> Option<[u8; 12]>,
    ) -> io::Result<bool> {
        if Instant::now() >= self.deadline {
            return Ok(false);
        }
        if self.received < self.request.len() {
            let n = self.socket.read(&mut self.request[self.received..])?;
            if n == 0 {
                return Ok(false);
            }
            self.received += n;
            if self.received < self.request.len() {
                return Ok(true);
            }
            if self.disconnected() {
                return Ok(false);
            }
            self.reply = handle(self.token, &self.request);
        }
        self.flush()
    }

    fn flush(&mut self) -> io::Result<bool> {
        let Some(reply) = &self.reply else {
            return Ok(!self.disconnected());
        };
        if self.sent == reply.len() {
            return Ok(false);
        }
        let n = self.socket.write(&reply[self.sent..])?;
        self.sent += n;
        Ok(n != 0 && self.sent < reply.len())
    }
}

pub struct Server {
    listener: UnixListener,
    peers: Vec<Peer>,
    next_token: u64,
    _endpoint: Endpoint,
}

impl Server {
    pub fn bind(root: &Path) -> crate::Result<Self> {
        Self::bind_named(root, NAME)
    }

    fn bind_named(root: &Path, name: &'static str) -> crate::Result<Self> {
        let (endpoint, listener) = Endpoint::bind(root, name)?;
        Ok(Self {
            listener,
            next_token: 1,
            peers: Vec::with_capacity(MAX_CLIENTS),
            _endpoint: endpoint,
        })
    }

    /// Handle available requests without waiting for a client or fragment.
    /// At most eight peers run in a turn so polling cannot starve tracking.
    pub fn service(&mut self, mut apply: impl FnMut(Request) -> ParameterResult) -> io::Result<()> {
        self.poll(|_, bytes| {
            Some(encode_result(Request::decode(bytes).and_then(|request| {
                let value = apply(request)?;
                request.valid_result(value).then_some(value).ok_or(NO_DATA)
            })))
        })
    }

    // Returning None defers the reply until the owner completes the operation.
    fn poll(
        &mut self,
        mut handle: impl FnMut(u64, &[u8; 20]) -> Option<[u8; 12]>,
    ) -> io::Result<()> {
        for _ in self.peers.len()..MAX_CLIENTS {
            match self.listener.accept() {
                Ok((socket, _)) => {
                    if let Ok(peer) = Peer::new(socket, self.next_token) {
                        self.next_token = self
                            .next_token
                            .checked_add(1)
                            .ok_or_else(|| io::Error::other("control request IDs exhausted"))?;
                        self.peers.push(peer);
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(e)
                    if e.kind() == io::ErrorKind::Interrupted
                        || e.kind() == io::ErrorKind::ConnectionAborted =>
                {
                    continue;
                }
                Err(e) => return Err(e),
            }
        }
        self.peers
            .retain_mut(|peer| match peer.advance(&mut handle) {
                Ok(keep) => keep,
                Err(e) => matches!(
                    e.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                ),
            });
        Ok(())
    }
}

#[cfg(test)]
mod tests;
