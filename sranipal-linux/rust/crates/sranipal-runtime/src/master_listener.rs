//! Loopback listener and connection admission for the ViveSR master and alive ports.
use std::{
    collections::HashMap,
    io,
    net::{Shutdown, TcpListener, TcpStream},
    os::{
        fd::{AsRawFd, FromRawFd, OwnedFd},
        unix::net::UnixStream,
    },
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

const MAX_PEERS: usize = 32;
const RESOURCE_BACKOFF: Duration = Duration::from_millis(50);

struct State {
    socket: Option<Arc<TcpListener>>,
    // Dropping the only writer wakes all current and future polls on cancel_read.
    cancel_write: Option<UnixStream>,
    next_token: u64,
    peers: HashMap<u64, TcpStream>,
}

pub struct MasterListener {
    port: u16,
    cancel_read: UnixStream,
    state: Mutex<State>,
}

impl MasterListener {
    pub fn bind(port: u16, backlog: i32) -> io::Result<Self> {
        if backlog < 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "Negative listener backlog",
            ));
        }
        let listener = bind_loopback(port, backlog)?;
        let port = listener.local_addr()?.port();
        let (cancel_read, cancel_write) = UnixStream::pair()?;
        Ok(Self {
            port,
            cancel_read,
            state: Mutex::new(State {
                socket: Some(Arc::new(listener)),
                cancel_write: Some(cancel_write),
                next_token: 1,
                peers: HashMap::with_capacity(MAX_PEERS),
            }),
        })
    }

    pub fn port(&self) -> u16 {
        self.port
    }

    /// Admit one blocking, close-on-exec peer. The caller owns its descriptor
    /// and releases the token after serving it, including on protocol errors.
    /// Connections above the limit are closed immediately. Stop returns None.
    pub fn accept(&self) -> io::Result<Option<(u64, OwnedFd)>> {
        let Some(socket) = self.state.lock().unwrap().socket.clone() else {
            return Ok(None);
        };
        while self.wait(Some(&socket), None)? {
            match self.admit(&socket) {
                Ok(Some(peer)) => return Ok(Some(peer)),
                Ok(None) => {}
                Err(error) => match error.raw_os_error() {
                    // Linux can return already-pending network errors for the individual
                    // connection from accept(). Other queued peers are still serviceable.
                    Some(
                        libc::EAGAIN
                        | libc::EINTR
                        | libc::ECONNABORTED
                        | libc::EPROTO
                        | libc::ENETDOWN
                        | libc::ENOPROTOOPT
                        | libc::EHOSTDOWN
                        | libc::ENONET
                        | libc::EHOSTUNREACH
                        | libc::EOPNOTSUPP
                        | libc::ENETUNREACH,
                    ) => {}
                    Some(libc::EMFILE | libc::ENFILE | libc::ENOBUFS | libc::ENOMEM) => {
                        // A queued connection keeps the listening fd readable even when
                        // the process cannot allocate two descriptors. Wait on stop only.
                        if !self.wait(None, Some(RESOURCE_BACKOFF))? {
                            return Ok(None);
                        }
                    }
                    _ => return Err(error),
                },
            }
        }
        Ok(None)
    }

    fn admit(&self, socket: &TcpListener) -> io::Result<Option<(u64, OwnedFd)>> {
        let (peer, _) = socket.accept()?;
        let mut state = self.state.lock().unwrap();
        if state.socket.is_none() || state.peers.len() == MAX_PEERS {
            return Ok(None);
        }
        let retained = peer.try_clone()?;
        let token = state.next_token;
        state.next_token = token
            .checked_add(1)
            .ok_or_else(|| io::Error::other("Peer token exhausted"))?;
        state.peers.insert(token, retained);
        Ok(Some((token, peer.into())))
    }

    fn wait(&self, socket: Option<&TcpListener>, timeout: Option<Duration>) -> io::Result<bool> {
        let start = Instant::now();
        let entry = |fd| libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        };
        let mut fds = [
            entry(self.cancel_read.as_raw_fd()),
            entry(socket.map_or(-1, AsRawFd::as_raw_fd)),
        ];
        loop {
            // Both sockets are owned across poll. Stop never reuses these fd
            // numbers while a worker is waiting on them.
            let ms = timeout.map_or(-1, |limit| {
                limit
                    .saturating_sub(start.elapsed())
                    .as_nanos()
                    .div_ceil(1_000_000) as i32
            });
            let result = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, ms) };
            if result >= 0 {
                return Ok(fds[0].revents == 0);
            }
            let error = io::Error::last_os_error();
            if error.kind() != io::ErrorKind::Interrupted {
                return Err(error);
            }
        }
    }

    pub fn release(&self, token: u64) {
        self.state.lock().unwrap().peers.remove(&token);
    }

    /// Interrupt workers through the retained socket for that exact admission.
    /// Local copies of the listening socket live only until pending accepts wake.
    pub fn stop(&self) {
        let mut state = self.state.lock().unwrap();
        if state.socket.take().is_some() {
            state.cancel_write.take();
            for peer in state.peers.values() {
                let _ = peer.shutdown(Shutdown::Both);
            }
        }
    }
}

impl Drop for MasterListener {
    fn drop(&mut self) {
        self.stop();
    }
}

fn bind_loopback(port: u16, backlog: i32) -> io::Result<TcpListener> {
    let flags = libc::SOCK_STREAM | libc::SOCK_NONBLOCK | libc::SOCK_CLOEXEC;
    let raw = unsafe { libc::socket(libc::AF_INET, flags, 0) };
    if raw < 0 {
        return Err(io::Error::last_os_error());
    }
    // socket returned a fresh descriptor, including on errors below.
    let fd = unsafe { OwnedFd::from_raw_fd(raw) };
    let enabled: libc::c_int = 1;
    if unsafe {
        libc::setsockopt(
            raw,
            libc::SOL_SOCKET,
            libc::SO_REUSEADDR,
            (&enabled as *const libc::c_int).cast(),
            std::mem::size_of_val(&enabled) as _,
        )
    } < 0
    {
        return Err(io::Error::last_os_error());
    }
    let address = libc::sockaddr_in {
        sin_family: libc::AF_INET as _,
        sin_port: port.to_be(),
        sin_addr: libc::in_addr {
            s_addr: u32::from_ne_bytes([127, 0, 0, 1]),
        },
        sin_zero: [0; 8],
    };
    if unsafe {
        libc::bind(
            raw,
            (&address as *const libc::sockaddr_in).cast(),
            std::mem::size_of_val(&address) as _,
        )
    } < 0
        || unsafe { libc::listen(raw, backlog) } < 0
    {
        return Err(io::Error::last_os_error());
    }
    Ok(TcpListener::from(fd))
}

#[cfg(test)]
mod tests;
