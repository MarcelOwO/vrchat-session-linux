//! An SDK clock update completes on the USB sampling turn that services it.
use super::{Server, INVALID, NO_DATA, TIMEOUT};
use crate::{
    eye_stream::driver::ClockRequests,
    local_endpoint::client::{connect, transfer},
};
use sranipal_core::eye_clock::Completion;
use std::{
    io,
    path::Path,
    time::{Duration, Instant},
};

const NAME: &str = "eye-timesync.sock";
const REQUEST: [u8; 20] = *b"SRPARAM1\x04\0\0\0\0\0\0\0\0\0\0\0";
const REQUEST_WAIT: Duration = Duration::from_millis(400);

fn response(status: i32) -> [u8; 12] {
    let mut bytes = [0; 12];
    bytes[..4].copy_from_slice(&status.to_le_bytes());
    bytes
}

pub(crate) fn request(root: &Path) -> i32 {
    let deadline = Instant::now() + TIMEOUT;
    let socket = match connect(root, NAME, deadline) {
        Ok(socket) => socket,
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
            ) =>
        {
            return 1023
        }
        Err(_) => return NO_DATA,
    };
    let Ok(bytes) = transfer::<12>(socket, &REQUEST, deadline) else {
        return NO_DATA;
    };
    let status = i32::from_le_bytes(bytes[..4].try_into().unwrap());
    match status {
        0 if f64::from_le_bytes(bytes[4..].try_into().unwrap()) == 0.0 => 0,
        -1 | INVALID => status,
        _ => NO_DATA,
    }
}

pub(crate) struct ClockServer {
    server: Server,
    active: Option<(u64, Instant)>,
    submitted: bool,
}

impl ClockServer {
    pub(crate) fn bind(root: &Path) -> crate::Result<Self> {
        Ok(Self {
            server: Server::bind_named(root, NAME)?,
            active: None,
            submitted: false,
        })
    }

    pub(crate) fn service(&mut self) -> io::Result<()> {
        if let Some((token, _)) = self.active {
            if !self.is_waiting(token) {
                self.complete(Completion {
                    token,
                    status: NO_DATA,
                });
            }
        }
        self.server.poll(|token, bytes| {
            if bytes[..12] != REQUEST[..12]
                || f64::from_le_bytes(bytes[12..].try_into().unwrap()) != 0.0
            {
                return Some(response(INVALID));
            }
            if self.active.is_some() {
                return Some(response(NO_DATA));
            }
            self.active = Some((token, Instant::now() + REQUEST_WAIT));
            self.submitted = false;
            None
        })
    }
}

impl ClockRequests for ClockServer {
    fn take(&mut self) -> Option<u64> {
        let (token, _) = self.active?;
        if self.submitted || !self.is_waiting(token) {
            return None;
        }
        self.submitted = true;
        Some(token)
    }

    fn is_waiting(&self, token: u64) -> bool {
        self.active
            .is_some_and(|(id, until)| id == token && Instant::now() < until)
            && self
                .server
                .peers
                .iter()
                .any(|p| p.token == token && Instant::now() < p.deadline && !p.disconnected())
    }

    fn complete(&mut self, done: Completion) {
        let Some((token, until)) = self.active else {
            return;
        };
        if token != done.token {
            return;
        }
        if let Some(peer) = self.server.peers.iter_mut().find(|p| p.token == token) {
            let status = if Instant::now() < until {
                done.status
            } else {
                NO_DATA
            };
            peer.reply = Some(response(status));
            // Complete promptly even if the next bulk read uses its entire deadline.
            // The listener finishes partial writes and retires disconnected peers.
            let _ = peer.flush();
        }
        self.active = None;
    }
}

#[cfg(test)]
mod tests {
    use super::super::tests::Dir;
    use super::*;
    use std::{
        io::{Read, Write},
        os::unix::net::UnixStream,
    };

    fn peer(root: &Path, bytes: &[u8]) -> UnixStream {
        let mut stream = UnixStream::connect(root.join(NAME)).unwrap();
        stream.set_read_timeout(Some(TIMEOUT)).unwrap();
        stream.write_all(bytes).unwrap();
        stream
    }
    fn read(stream: &mut UnixStream, expected: i32) {
        let mut reply = [0; 12];
        stream.read_exact(&mut reply).unwrap();
        assert_eq!(reply, response(expected));
    }

    #[test]
    fn only_one_sample_is_requested_and_its_matching_usb_result_completes_the_caller() {
        let dir = Dir::new();
        let mut server = ClockServer::bind(&dir.0).unwrap();
        let mut first = peer(&dir.0, &REQUEST[..8]);
        let mut invalid = peer(&dir.0, &super::super::Request::Get.encode());
        server.service().unwrap();
        read(&mut invalid, INVALID);
        assert!(server.take().is_none());
        first.write_all(&REQUEST[8..]).unwrap();
        server.service().unwrap();
        let token = server.take().unwrap();
        assert!(server.take().is_none() && server.is_waiting(token));
        let mut second = peer(&dir.0, &REQUEST);
        server.service().unwrap();
        read(&mut second, NO_DATA);
        server.complete(Completion {
            token: token + 1,
            status: 0,
        });
        assert!(server.is_waiting(token));
        server.complete(Completion { token, status: -1 });
        read(&mut first, -1);
        let abandoned = peer(&dir.0, &REQUEST);
        server.service().unwrap();
        drop(abandoned);
        assert!(server.take().is_none());
        let mut next = peer(&dir.0, &REQUEST);
        server.service().unwrap();
        let id = server.take().unwrap();
        assert_ne!(id, token);
        server.active = Some((id, Instant::now()));
        server.service().unwrap();
        read(&mut next, NO_DATA);
        assert!(!server.is_waiting(id));
    }
}
