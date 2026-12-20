//! Same-user read-only snapshots for the existing sranipal-linux-status client.
use crate::local_endpoint::{same_user, Endpoint};
use crate::Result;
use std::{
    io::{self, Read, Write},
    os::{
        fd::AsRawFd,
        unix::net::{UnixListener, UnixStream},
    },
    path::Path,
    sync::{Arc, Mutex},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

const NAME: &str = "face-diagnostics.sock";
const MAGIC: &[u8; 8] = b"SRDIAG01";
const MAX_BODY: usize = 16_384;
const TIMEOUT: Duration = Duration::from_millis(250);
type Snapshot = Arc<Mutex<Arc<[u8]>>>;

pub struct FacialDiagnostics {
    body: Snapshot,
    stop: UnixStream,
    worker: Option<JoinHandle<()>>,
    _endpoint: Endpoint,
}

impl FacialDiagnostics {
    pub fn start(directory: &Path, snapshot: &serde_json::Value) -> Result<Self> {
        let (endpoint, listener) = Endpoint::bind(directory, NAME)?;
        let body = Arc::new(Mutex::new(packet(snapshot)?));
        let current = Arc::clone(&body);
        let (stop, cancel) = UnixStream::pair()?;
        let worker = thread::Builder::new()
            .name("sr-facial-status".into())
            .spawn(move || serve(listener, cancel, current))?;
        Ok(Self {
            body,
            stop,
            worker: Some(worker),
            _endpoint: endpoint,
        })
    }

    pub fn update(&self, snapshot: &serde_json::Value) -> Result<()> {
        let bytes = packet(snapshot)?;
        *self.body.lock().unwrap_or_else(|e| e.into_inner()) = bytes;
        Ok(())
    }
}

fn packet(snapshot: &serde_json::Value) -> Result<Arc<[u8]>> {
    let body = snapshot.to_string();
    if body.len() > MAX_BODY {
        return Err(crate::Error::Invalid(
            "oversized facial diagnostics snapshot",
        ));
    }
    let mut bytes = Vec::with_capacity(4 + body.len());
    bytes.extend((body.len() as u32).to_le_bytes());
    bytes.extend(body.as_bytes());
    Ok(bytes.into())
}

fn serve(listener: UnixListener, cancel: UnixStream, body: Snapshot) {
    let entry = |fd| libc::pollfd {
        fd,
        events: libc::POLLIN,
        revents: 0,
    };
    let mut fds = [entry(cancel.as_raw_fd()), entry(listener.as_raw_fd())];
    loop {
        // The worker owns both descriptors until it exits. Shutdown wakes an
        // otherwise idle listener without polling the camera or a timer.
        if unsafe { libc::poll(fds.as_mut_ptr(), 2, -1) } < 0 {
            if io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
                continue;
            }
            break;
        }
        if fds[0].revents != 0 {
            break;
        }
        match listener.accept() {
            Ok((peer, _)) => {
                let _ = respond(peer, &body);
            }
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::WouldBlock
                        | io::ErrorKind::Interrupted
                        | io::ErrorKind::ConnectionAborted
                ) => {}
            Err(_) => break,
        }
    }
}

fn respond(mut peer: UnixStream, body: &Snapshot) -> io::Result<()> {
    same_user(&peer)?;
    let until = Instant::now() + TIMEOUT;
    let mut request = [0; 8];
    let mut received = 0;
    while received < request.len() {
        let now = Instant::now();
        if now >= until {
            return Ok(());
        }
        peer.set_read_timeout(Some(until - now))?;
        let n = peer.read(&mut request[received..])?;
        if n == 0 {
            return Ok(());
        }
        received += n;
    }
    if &request == MAGIC {
        let packet = Arc::clone(&body.lock().unwrap_or_else(|e| e.into_inner()));
        peer.set_write_timeout(Some(TIMEOUT))?;
        peer.write_all(&packet)?;
    }
    Ok(())
}

impl Drop for FacialDiagnostics {
    fn drop(&mut self) {
        let _ = self.stop.shutdown(std::net::Shutdown::Both);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}
