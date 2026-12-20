//! Same-user SRCALIB1 mailbox. Acquisition owns the Device and calls service
//! between USB turns. A short or stalled client never waits on that thread.
mod handles;
#[cfg(test)]
mod tests;

use crate::local_endpoint::{same_user, Endpoint};
use handles::Allocator;
use std::{
    io::{self, Read, Write},
    os::{
        fd::AsRawFd,
        unix::net::{UnixListener, UnixStream},
    },
    path::Path,
    time::{Duration, Instant},
};

const INVALID: i32 = 1;
const NO_DATA: i32 = 13;
const BUSY: i32 = 1017;
const WRONG_HANDLE: i32 = 1025;
const MAX_CLIENTS: usize = 8;
const MAX_DETAIL: usize = 1024;
const NAME: &str = "eye-calibration.sock";

pub(crate) struct CommandResult {
    pub raw: Option<u32>,
    pub htc: Option<i32>,
    pub outcome: i32,
    pub stop_reported_inactive: bool,
    pub detail: Option<String>,
    pub followup: Option<u32>,
}

pub(crate) trait Control {
    fn submit(&mut self, command: i32, xyz: [f32; 3]) -> Result<(), i32>;
    fn take_result(&mut self) -> Option<CommandResult>;
    fn can_release(&self) -> bool;
    fn released(&mut self) {}
}

struct Response {
    status: i32,
    id: i32,
    raw: u32,
    htc: i32,
    outcome: i32,
    detail: Option<String>,
}

impl Response {
    fn status(status: i32) -> Self {
        Self {
            status,
            id: 0,
            raw: u32::MAX,
            htc: i32::MIN,
            outcome: 0,
            detail: None,
        }
    }
    fn id(id: i32) -> Self {
        Self {
            id,
            ..Self::status(0)
        }
    }
    fn bytes(self) -> Vec<u8> {
        let mut bytes = Vec::with_capacity(20);
        bytes.extend(self.status.to_le_bytes());
        bytes.extend(self.id.to_le_bytes());
        bytes.extend(self.raw.to_le_bytes());
        bytes.extend(self.htc.to_le_bytes());
        bytes.extend(self.outcome.to_le_bytes());
        if let Some(detail) = self.detail {
            let mut text = String::new();
            for ch in detail.chars().take(MAX_DETAIL) {
                let ch = if ch != ' '
                    && (ch.is_control()
                        || ch.is_whitespace()
                        || ch.escape_debug().take(2).eq(['\\', 'u']))
                {
                    ' '
                } else {
                    ch
                };
                if text.len() + ch.len_utf8() > MAX_DETAIL {
                    break;
                }
                text.push(ch);
            }
            bytes.extend((text.len() as u16).to_le_bytes());
            bytes.extend(text.as_bytes());
        }
        bytes
    }
}

#[derive(PartialEq)]
enum Waiting {
    Acquire,
    Lookup,
}
enum Answer {
    Ready(Response),
    Waiting(Waiting),
}

struct Mailbox {
    allocator: Allocator,
    allocating: Option<(i32, i32)>,
    handle: Option<i32>,
    token: Option<(i32, i32)>,
    next_request: i64,
    current_request: i32,
    last: Option<CommandResult>,
}

impl Mailbox {
    fn request(&mut self, data: &[u8; 32], control: &mut impl Control) -> Result<Answer, i32> {
        if &data[..8] != b"SRCALIB1" {
            return Err(INVALID);
        }
        let word = |offset| i32::from_le_bytes(data[offset..offset + 4].try_into().unwrap());
        let (op, handle, cmd) = (word(8), word(12), word(16));
        let token = (handle, cmd);
        let mut xyz = [20, 24, 28]
            .map(|offset| f32::from_le_bytes(data[offset..offset + 4].try_into().unwrap()));
        match op {
            1 => {
                if self.allocating.is_some() || self.handle.is_some() || !self.allocator.begin() {
                    return Err(BUSY);
                }
                self.allocating = Some(token);
                return Ok(Answer::Waiting(Waiting::Acquire));
            }
            12 => {
                if token == (0, 0) {
                    return Err(NO_DATA);
                }
                if self.allocating == Some(token) {
                    return Ok(Answer::Waiting(Waiting::Lookup));
                }
                if self.token == Some(token) {
                    return Ok(Answer::Ready(Response::id(self.handle.ok_or(NO_DATA)?)));
                }
                return Err(NO_DATA);
            }
            2..=11 | 13 => (),
            _ => return Err(INVALID),
        }
        if op == 6 && !matches!(cmd, 0 | 1) {
            return Err(INVALID);
        }
        if self.handle.ok_or(-2)? != handle {
            return Err(WRONG_HANDLE);
        }
        let reply = match op {
            2 | 13 => {
                if !control.can_release() {
                    return Err(BUSY);
                }
                if let Some(result) = control.take_result() {
                    self.last = Some(result);
                }
                if op == 13
                    && (cmd != self.current_request
                        || !self.last.as_ref().is_some_and(|r| r.stop_reported_inactive))
                {
                    return Err(BUSY);
                }
                control.released();
                self.handle = None;
                self.token = None;
                self.last = None;
                Response::status(0)
            }
            4 | 5 | 8 | 11 => {
                if let Some(result) = control.take_result() {
                    self.last = Some(result);
                }
                let result = self.last.as_ref().ok_or(NO_DATA)?;
                let mut response = Response::id(self.current_request);
                if op == 8 {
                    if let Some(raw) = result.followup {
                        response.raw = raw;
                        response.outcome = 1;
                    }
                } else {
                    response.raw = result.raw.unwrap_or(u32::MAX);
                    response.htc = result.htc.unwrap_or(i32::MIN);
                    response.outcome = result.outcome;
                    if op == 11 {
                        response.detail = Some(
                            result
                                .detail
                                .as_deref()
                                .unwrap_or("")
                                .chars()
                                .take(MAX_DETAIL)
                                .collect(),
                        );
                    }
                }
                if op == 5 {
                    self.last = None;
                }
                response
            }
            _ => {
                let command = match op {
                    3 if (7..=12).contains(&cmd) => cmd,
                    6 => {
                        xyz = [cmd as f32, 0., 0.];
                        13
                    }
                    7 => 14,
                    9 => 15,
                    10 => 16,
                    _ => return Err(INVALID),
                };
                let id = i32::try_from(self.next_request).map_err(|_| BUSY)?;
                control.submit(command, xyz)?;
                self.next_request += 1;
                self.current_request = id;
                self.last = None;
                Response::id(id)
            }
        };
        Ok(Answer::Ready(reply))
    }
}

enum PeerState {
    Reading,
    Waiting(Waiting),
    Writing(Vec<u8>, usize),
}
struct Peer {
    stream: UnixStream,
    deadline: Instant,
    data: [u8; 32],
    read: usize,
    state: PeerState,
}

impl Peer {
    fn new(stream: UnixStream) -> io::Result<Self> {
        same_user(&stream)?;
        stream.set_nonblocking(true)?;
        Ok(Self {
            stream,
            deadline: Instant::now() + Duration::from_millis(500),
            data: [0; 32],
            read: 0,
            state: PeerState::Reading,
        })
    }
    fn disconnected(&self) -> bool {
        let mut p = libc::pollfd {
            fd: self.stream.as_raw_fd(),
            events: 0,
            revents: 0,
        };
        (unsafe { libc::poll(&mut p, 1, 0) }) > 0
            && p.revents & (libc::POLLERR | libc::POLLHUP) != 0
    }
    fn reply(&mut self, response: Response) {
        self.state = PeerState::Writing(response.bytes(), 0);
    }
    fn advance(&mut self, mailbox: &mut Mailbox, control: &mut impl Control) -> io::Result<bool> {
        if Instant::now() >= self.deadline || self.disconnected() {
            return Ok(false);
        }
        if matches!(self.state, PeerState::Reading) {
            let count = self.stream.read(&mut self.data[self.read..])?;
            if count == 0 {
                return Ok(false);
            }
            self.read += count;
            if self.read < self.data.len() {
                return Ok(true);
            }
            match mailbox.request(&self.data, control) {
                Ok(Answer::Waiting(kind)) => self.state = PeerState::Waiting(kind),
                Ok(Answer::Ready(reply)) => self.reply(reply),
                Err(code) => self.reply(Response::status(code)),
            }
        }
        if let PeerState::Writing(data, sent) = &mut self.state {
            let count = self.stream.write(&data[*sent..])?;
            *sent += count;
            return Ok(count != 0 && *sent < data.len());
        }
        Ok(true)
    }
}

pub(crate) struct Server {
    _endpoint: Endpoint,
    listener: UnixListener,
    peers: Vec<Peer>,
    mailbox: Mailbox,
}

impl Server {
    pub(crate) fn bind(root: &Path) -> crate::Result<Self> {
        let (endpoint, listener) = Endpoint::bind(root, NAME)?;
        Ok(Self {
            _endpoint: endpoint,
            listener,
            peers: Vec::with_capacity(MAX_CLIENTS),
            mailbox: Mailbox {
                allocator: Allocator::new(root)?,
                allocating: None,
                handle: None,
                token: None,
                next_request: 1,
                current_request: 0,
                last: None,
            },
        })
    }

    pub(crate) fn service(&mut self, control: &mut impl Control) -> io::Result<()> {
        if let Some(token) = self.mailbox.allocating {
            if let Some(result) = self.mailbox.allocator.completion() {
                self.mailbox.allocating = None;
                self.mailbox.handle = result;
                self.mailbox.token = result.and((token != (0, 0)).then_some(token));
                for peer in &mut self.peers {
                    if let PeerState::Waiting(ref kind) = peer.state {
                        let code = if *kind == Waiting::Acquire {
                            BUSY
                        } else {
                            NO_DATA
                        };
                        peer.reply(result.map_or_else(|| Response::status(code), Response::id));
                    }
                }
            }
        }
        for _ in self.peers.len()..MAX_CLIENTS {
            match self.listener.accept() {
                Ok((socket, _)) => {
                    if let Ok(peer) = Peer::new(socket) {
                        self.peers.push(peer);
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::Interrupted | io::ErrorKind::ConnectionAborted
                    ) =>
                {
                    continue
                }
                Err(e) => return Err(e),
            }
        }
        self.peers
            .retain_mut(|peer| match peer.advance(&mut self.mailbox, control) {
                Ok(keep) => keep,
                Err(e) => matches!(
                    e.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                ),
            });
        Ok(())
    }
}
