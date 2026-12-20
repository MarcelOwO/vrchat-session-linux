//! Transport for accepted ViveSR master and liveness connections.
use std::{
    io::{self, BufRead, BufReader, Read},
    os::fd::{AsRawFd, BorrowedFd, OwnedFd},
    time::{Duration, Instant},
};

const REQ: [u8; 8] = [0, b'S', b'P', 0, 0, 0x30, 0, 0];
const REP: [u8; 8] = [0, b'S', b'P', 0, 0, 0x31, 0, 0];
pub const MAX_BODY: usize = crate::master_wire::MAX_REPLY_BYTES;

struct Socket {
    fd: OwnedFd,
    timeout: Option<Duration>,
}

impl Socket {
    // MSG_DONTWAIT leaves the descriptor's shared file status flags untouched.
    // The host can interrupt a pending operation by shutting down its original socket.
    fn transfer(
        &self,
        events: libc::c_short,
        start: Instant,
        operation: impl Fn() -> libc::ssize_t,
    ) -> io::Result<usize> {
        loop {
            let result = operation();
            if result >= 0 {
                return Ok(result as usize);
            }
            let error = io::Error::last_os_error();
            match error.kind() {
                io::ErrorKind::Interrupted => self.check_timeout(start)?,
                io::ErrorKind::WouldBlock if self.timeout != Some(Duration::ZERO) => {
                    self.wait(events, start)?
                }
                _ => return Err(error),
            }
        }
    }

    fn check_timeout(&self, start: Instant) -> io::Result<()> {
        if self
            .timeout
            .is_some_and(|t| !t.is_zero() && start.elapsed() >= t)
        {
            Err(io::ErrorKind::TimedOut.into())
        } else {
            Ok(())
        }
    }

    fn wait(&self, events: libc::c_short, start: Instant) -> io::Result<()> {
        loop {
            self.check_timeout(start)?;
            let ms = self.timeout.map_or(-1, |t| {
                t.saturating_sub(start.elapsed())
                    .as_nanos()
                    .div_ceil(1_000_000)
                    .min(i32::MAX as u128) as i32
            });
            let mut entry = libc::pollfd {
                fd: self.fd.as_raw_fd(),
                events,
                revents: 0,
            };
            // The owned fd and pollfd remain valid throughout the call.
            let result = unsafe { libc::poll(&mut entry, 1, ms) };
            if result > 0 {
                return Ok(());
            }
            if result < 0 {
                let error = io::Error::last_os_error();
                if error.kind() != io::ErrorKind::Interrupted {
                    return Err(error);
                }
            }
        }
    }

    // A single sendmsg can write the header and borrowed payload without a
    // concatenation or a separate small TCP write. Partial sends share one deadline.
    fn send(&self, header: &[u8], body: &[u8]) -> io::Result<()> {
        let start = Instant::now();
        let mut sent = 0;
        while sent < header.len() + body.len() {
            self.check_timeout(start)?;
            let parts = [
                &header[sent.min(header.len())..],
                &body[sent.saturating_sub(header.len())..],
            ];
            let mut vectors = parts.map(|p| libc::iovec {
                iov_base: p.as_ptr().cast_mut().cast(),
                iov_len: p.len(),
            });
            // sendmsg reads the two slices for this call; no ancillary data or address.
            let mut message: libc::msghdr = unsafe { std::mem::zeroed() };
            message.msg_iov = vectors.as_mut_ptr();
            message.msg_iovlen = vectors.len();
            let count = self.transfer(libc::POLLOUT, start, || unsafe {
                libc::sendmsg(
                    self.fd.as_raw_fd(),
                    &message,
                    libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL,
                )
            })?;
            if count == 0 {
                return Err(io::ErrorKind::WriteZero.into());
            }
            sent += count;
        }
        Ok(())
    }
}

impl Read for Socket {
    fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
        let ptr = bytes.as_mut_ptr();
        // Each raw receive gets the socket timeout, as with Python's buffered reader.
        self.transfer(libc::POLLIN, Instant::now(), || unsafe {
            libc::recv(
                self.fd.as_raw_fd(),
                ptr.cast(),
                bytes.len(),
                libc::MSG_DONTWAIT,
            )
        })
    }
}

struct Connection(BufReader<Socket>);

impl Connection {
    fn accept(fd: BorrowedFd<'_>, timeout: Option<Duration>) -> io::Result<Self> {
        let socket = Socket {
            fd: fd.try_clone_to_owned()?,
            timeout,
        };
        let mut reader = BufReader::new(socket);
        let mut hello = [0; 8];
        match reader.read_exact(&mut hello) {
            Ok(()) if hello == REQ => {}
            Err(error) if error.kind() != io::ErrorKind::UnexpectedEof => return Err(error),
            _ => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "Expected a nanomsg REQ peer",
                ))
            }
        }
        reader.get_ref().send(&REP, &[])?;
        Ok(Self(reader))
    }

    // Liveness peers discard their payload. A master peer grows its buffer as
    // bytes actually arrive, bounded by the validated frame size.
    fn request(
        &mut self,
        minimum: usize,
        mut body: Option<&mut Vec<u8>>,
    ) -> io::Result<Option<[u8; 4]>> {
        let mut prefix = [0; 8];
        let n = self.0.read(&mut prefix)?;
        if n == 0 {
            return Ok(None);
        }
        self.0.read_exact(&mut prefix[n..])?;
        let length = u64::from_be_bytes(prefix);
        if !(minimum as u64 + 4..=MAX_BODY as u64 + 4).contains(&length) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Invalid runtime request size",
            ));
        }
        let mut id = [0; 4];
        self.0.read_exact(&mut id)?;
        let body_len = length as usize - id.len();
        if let Some(bytes) = body.as_mut() {
            bytes.clear();
        }
        let mut remaining = body_len;
        while remaining > 0 {
            let available = self.0.fill_buf()?;
            if available.is_empty() {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "Truncated context request",
                ));
            }
            let n = remaining.min(available.len());
            if let Some(bytes) = body.as_mut() {
                if bytes.capacity() - bytes.len() < n {
                    let capacity = (bytes.capacity() * 2).max(bytes.len() + n).min(body_len);
                    bytes
                        .try_reserve_exact(capacity - bytes.len())
                        .map_err(|_| io::Error::from(io::ErrorKind::OutOfMemory))?;
                }
                bytes.extend_from_slice(&available[..n]);
            }
            self.0.consume(n);
            remaining -= n;
        }
        if id[0] & 0x80 == 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Invalid nanomsg request ID",
            ));
        }
        Ok(Some(id))
    }

    fn reply(&self, id: [u8; 4], body: &[u8]) -> io::Result<()> {
        let mut header = [0; 12];
        header[..8].copy_from_slice(&(body.len() as u64 + 4).to_be_bytes());
        header[8..].copy_from_slice(&id);
        self.0.get_ref().send(&header, body)
    }
}

enum State {
    Ready,
    Pending([u8; 4]),
    Eof,
    Failed,
}

pub struct MasterPeer {
    connection: Connection,
    state: State,
    body: Vec<u8>,
}

impl MasterPeer {
    pub fn accept(fd: BorrowedFd<'_>, timeout: Option<Duration>) -> io::Result<Self> {
        Ok(Self {
            connection: Connection::accept(fd, timeout)?,
            state: State::Ready,
            body: Vec::new(),
        })
    }

    pub fn read_request(&mut self) -> io::Result<Option<&[u8]>> {
        match self.state {
            State::Ready => {}
            State::Eof => return Ok(None),
            _ => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "Peer cannot read a new request",
                ))
            }
        }
        self.state = State::Failed;
        match self.connection.request(14, Some(&mut self.body))? {
            Some(id) => {
                self.state = State::Pending(id);
                Ok(Some(&self.body))
            }
            None => {
                self.state = State::Eof;
                Ok(None)
            }
        }
    }

    pub fn reply(&mut self, payload: &[u8]) -> io::Result<()> {
        let State::Pending(id) = self.state else {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "Peer has no request to reply to",
            ));
        };
        if payload.len() > MAX_BODY {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "Reply exceeds transport limit",
            ));
        }
        self.state = State::Failed;
        self.connection.reply(id, payload)?;
        self.state = State::Ready;
        Ok(())
    }
}

pub fn serve_alive(fd: BorrowedFd<'_>, timeout: Option<Duration>) -> io::Result<()> {
    let mut connection = Connection::accept(fd, timeout)?;
    while let Some(id) = connection.request(0, None)? {
        connection.reply(id, &[0])?;
    }
    Ok(())
}

#[cfg(test)]
mod tests;
