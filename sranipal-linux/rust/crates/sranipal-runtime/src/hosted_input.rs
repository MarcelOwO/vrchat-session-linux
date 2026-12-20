//! Same-user facial capture events consumed by the Python ViveSR runtime host.
//! The producer snapshots each packed image and model output once and sends it
//! to ready subscribers. Each has a private two-event queue and its own writer.
use crate::local_endpoint::{same_user, Endpoint};
use crate::{facial::Batch, Error, Result};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, VecDeque},
    fs::File,
    io::{self, Read, Write},
    net::Shutdown,
    os::{
        fd::AsRawFd,
        unix::net::{UnixListener, UnixStream},
    },
    path::Path,
    sync::{Arc, Condvar, Mutex, MutexGuard},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};
const NAME: &str = "facial-input.sock";
const IMAGE_BYTES: usize = 320000;
const RAW_COUNT: usize = 30;
const PAYLOAD_SIZE: usize = 16 + 32 + 8 + 8 + 4 + 8 + IMAGE_BYTES + 4 * RAW_COUNT;
const IO_TIMEOUT: Duration = Duration::from_millis(500);
const IDLE_POLL: Duration = Duration::from_millis(100);
const MAX_CLIENTS: usize = 4;

type Packet = Arc<Vec<u8>>;
struct Peer {
    socket: UnixStream,
    pending: VecDeque<Packet>,
    ready: bool,
}
#[derive(Default, serde::Serialize)]
struct Counters {
    published: u64,
    enqueued: u64,
    sent: u64,
    queue_drops: u64,
    generation_drops: u64,
    stale_generation_inputs: u64,
    rejected_clients: u64,
    transport_errors: u64,
}
#[derive(Default)]
struct State {
    closed: bool,
    paused: bool,
    generation: u64,
    index: u64,
    peers: BTreeMap<u64, Peer>,
    stats: Counters,
    last_error: Option<String>,
}
#[derive(Default)]
struct Shared {
    state: Mutex<State>,
    wake: Condvar,
}
impl Shared {
    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }
    fn stop(&self) {
        let mut state = self.lock();
        state.closed = true;
        for p in state.peers.values() {
            let _ = p.socket.shutdown(Shutdown::Both);
        }
        self.wake.notify_all();
    }
}

pub struct FacialInputServer {
    endpoint: Option<Endpoint>,
    thread: Option<JoinHandle<()>>,
    shared: Arc<Shared>,
    producer: [u8; 16],
    source: [u8; 32],
}
impl FacialInputServer {
    pub fn start(directory: &Path, source_id: &str) -> Result<Self> {
        if source_id.is_empty() {
            return Err(Error::Invalid("facial source identity is empty"));
        }
        let source = Sha256::digest(source_id.as_bytes()).into();
        let mut producer = [0; 16];
        File::open("/dev/urandom")?.read_exact(&mut producer)?;
        let (endpoint, listener) = Endpoint::bind(directory, NAME)?;
        let shared = Arc::new(Shared::default());
        let server = Arc::clone(&shared);
        let thread = thread::Builder::new()
            .name("sr-facial-input".into())
            .spawn(move || serve(listener, server))?;
        Ok(Self {
            endpoint: Some(endpoint),
            thread: Some(thread),
            shared,
            producer,
            source,
        })
    }
    pub fn next_generation(&mut self) -> Result<u64> {
        let mut s = self.shared.lock();
        if s.closed {
            return Err(Error::Closed);
        }
        s.generation = s
            .generation
            .checked_add(1)
            .ok_or(Error::Invalid("facial generation overflow"))?;
        s.paused = false;
        let mut dropped = 0;
        for peer in s.peers.values_mut() {
            dropped += peer.pending.len() as u64;
            peer.pending.clear();
        }
        s.stats.generation_drops += dropped;
        Ok(s.generation)
    }
    /// Drop queued input and signal capture loss to subscribed hosts without
    /// closing the listener or discarding the producer identity.
    pub fn retire_generation(&mut self) {
        let mut s = self.shared.lock();
        if s.paused {
            return;
        }
        s.paused = true;
        for (_, peer) in std::mem::take(&mut s.peers) {
            s.stats.generation_drops += peer.pending.len() as u64;
            let _ = peer.socket.shutdown(Shutdown::Both);
        }
        self.shared.wake.notify_all();
    }
    pub fn publish(&mut self, batch: &Batch, published_ns: u64, generation: u64) -> Result<bool> {
        if batch.pixels.len() != IMAGE_BYTES
            || batch
                .raw
                .iter()
                .any(|value| !value.is_finite() || *value < 0.)
        {
            return Err(Error::Invalid(
                "invalid packed facial input or model output",
            ));
        }
        let mut s = self.shared.lock();
        if s.closed {
            return Err(Error::Closed);
        }
        if s.paused || generation != s.generation {
            s.stats.stale_generation_inputs += 1;
            return Ok(false);
        }
        s.index = s
            .index
            .checked_add(1)
            .ok_or(Error::Invalid("facial input index overflow"))?;
        s.stats.published += 1;
        // Index all captures, even with no clients. A late subscriber starts at
        // the next event without copying a preview for an absent reader.
        if s.peers.values().any(|peer| peer.ready) {
            let mut packet = Vec::with_capacity(4 + PAYLOAD_SIZE);
            packet.extend((PAYLOAD_SIZE as u32).to_le_bytes());
            packet.extend(self.producer);
            packet.extend(self.source);
            packet.extend(generation.to_le_bytes());
            packet.extend(s.index.to_le_bytes());
            packet.extend(batch.timestamp.to_le_bytes());
            packet.extend(published_ns.to_le_bytes());
            packet.extend_from_slice(&batch.pixels);
            for f in batch.raw {
                packet.extend(f.to_le_bytes());
            }
            let packet = Arc::new(packet);
            let mut drops = 0;
            let mut enqueued = 0;
            for peer in s.peers.values_mut().filter(|peer| peer.ready) {
                if peer.pending.len() == 2 {
                    peer.pending.pop_front();
                    drops += 1;
                }
                peer.pending.push_back(packet.clone());
                enqueued += 1;
            }
            s.stats.queue_drops += drops;
            s.stats.enqueued += enqueued;
            self.shared.wake.notify_all();
        }
        Ok(true)
    }
    pub fn snapshot(&self) -> serde_json::Value {
        let state = self.shared.lock();
        let mut result = serde_json::json!(state.stats);
        result["clients"] = state
            .peers
            .values()
            .filter(|peer| peer.ready)
            .count()
            .into();
        result["peer_count"] = state.peers.len().into();
        result["running"] = (!state.closed).into();
        result["generation"] = state.generation.into();
        result["index"] = state.index.into();
        result["last_error"] = serde_json::json!(state.last_error);
        result
    }
    pub fn close(&mut self) -> Result<()> {
        self.shared.stop();
        let join = self.thread.take().map(|t| t.join());
        if let Some(mut endpoint) = self.endpoint.take() {
            endpoint.unlink()?;
        }
        if matches!(join, Some(Err(_))) {
            return Err(Error::Invalid("facial listener thread failed"));
        }
        Ok(())
    }
}
impl Drop for FacialInputServer {
    fn drop(&mut self) {
        let _ = self.close();
    }
}

fn handshake() -> [u8; 48] {
    // Model identity is SHA256(concat(binary graph digest, binary weight digest)).
    let (graph, params) = sranipal_core::model::Kind::Lip.hashes();
    let mut digest = Sha256::new();
    for hash in [graph, params] {
        for pair in hash.as_bytes().as_chunks::<2>().0 {
            digest.update([u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap()]);
        }
    }
    let mut bytes = [0; 48];
    bytes[..8].copy_from_slice(b"SRLPIN01");
    bytes[8..40].copy_from_slice(&digest.finalize());
    bytes[40..44].copy_from_slice(&(IMAGE_BYTES as u32).to_le_bytes());
    bytes[44..].copy_from_slice(&(RAW_COUNT as u32).to_le_bytes());
    bytes
}
fn remaining(deadline: Instant) -> io::Result<Duration> {
    deadline
        .checked_duration_since(Instant::now())
        .filter(|d| !d.is_zero())
        .ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "facial input transfer timed out"))
}
fn send(socket: &mut UnixStream, mut bytes: &[u8]) -> io::Result<()> {
    let deadline = Instant::now() + IO_TIMEOUT;
    while !bytes.is_empty() {
        socket.set_write_timeout(Some(remaining(deadline)?))?;
        match socket.write(bytes) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(n) => bytes = &bytes[n..],
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
    Ok(())
}
fn greet(socket: &mut UnixStream) -> io::Result<()> {
    same_user(socket)?;
    let deadline = Instant::now() + IO_TIMEOUT;
    let expected = handshake();
    let mut received = [0; 48];
    let mut cursor = 0;
    while cursor < received.len() {
        socket.set_read_timeout(Some(remaining(deadline)?))?;
        match socket.read(&mut received[cursor..]) {
            Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
            Ok(n) => cursor += n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
    if received != expected {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "unexpected facial protocol or model identity",
        ));
    }
    send(socket, &expected)
}
fn serve_peer(shared: &Shared, id: u64, mut socket: UnixStream) -> io::Result<()> {
    greet(&mut socket)?;
    if let Some(peer) = shared.lock().peers.get_mut(&id) {
        peer.ready = true;
    }
    loop {
        let state = shared.lock();
        let (mut state, _) = shared
            .wake
            .wait_timeout_while(state, IDLE_POLL, |s| {
                !s.closed && s.peers.get(&id).is_some_and(|p| p.pending.is_empty())
            })
            .unwrap_or_else(|e| e.into_inner());
        if state.closed {
            return Ok(());
        }
        let Some(peer) = state.peers.get_mut(&id) else {
            return Ok(());
        };
        let packet = peer.pending.pop_front();
        drop(state);
        if let Some(packet) = packet {
            send(&mut socket, &packet)?;
            shared.lock().stats.sent += 1;
        } else {
            let mut byte = 0u8;
            let count = unsafe {
                libc::recv(
                    socket.as_raw_fd(),
                    (&mut byte as *mut u8).cast(),
                    1,
                    libc::MSG_DONTWAIT | libc::MSG_PEEK,
                )
            };
            if count == 0 {
                return Ok(());
            }
            if count > 0 {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "unexpected data after facial handshake",
                ));
            }
            let err = io::Error::last_os_error();
            if !matches!(
                err.kind(),
                io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
            ) {
                return Err(err);
            }
        }
    }
}
fn serve(listener: UnixListener, shared: Arc<Shared>) {
    let mut workers: Vec<JoinHandle<()>> = Vec::new();
    let mut id = 0u64;
    while !shared.lock().closed {
        workers.retain(|w| !w.is_finished());
        match listener.accept() {
            Ok((socket, _)) => {
                let mut state = shared.lock();
                if state.closed {
                    break;
                }
                if state.peers.len() >= MAX_CLIENTS {
                    state.stats.rejected_clients += 1;
                    continue;
                }
                let control = match socket.try_clone() {
                    Ok(s) => s,
                    Err(e) => {
                        state.last_error = Some(e.to_string());
                        state.stats.transport_errors += 1;
                        continue;
                    }
                };
                id = id.wrapping_add(1);
                state.peers.insert(
                    id,
                    Peer {
                        socket: control,
                        pending: VecDeque::new(),
                        ready: false,
                    },
                );
                let server = shared.clone();
                let worker =
                    thread::Builder::new()
                        .name("sr-facial-peer".into())
                        .spawn(move || {
                            let result = serve_peer(&server, id, socket);
                            let mut s = server.lock();
                            if let Err(e) = result {
                                if !s.closed && s.peers.contains_key(&id) {
                                    s.last_error = Some(e.to_string());
                                    s.stats.transport_errors += 1;
                                }
                            }
                            s.peers.remove(&id);
                        });
                match worker {
                    Ok(w) => workers.push(w),
                    Err(e) => {
                        state.peers.remove(&id);
                        state.last_error = Some(e.to_string());
                        state.stats.transport_errors += 1;
                    }
                }
            }
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                // poll the listener rather than spinning or waking on each publication.
                let mut fd = libc::pollfd {
                    fd: listener.as_raw_fd(),
                    events: libc::POLLIN,
                    revents: 0,
                };
                if unsafe { libc::poll(&mut fd, 1, 50) } < 0 {
                    let e = io::Error::last_os_error();
                    if e.kind() != io::ErrorKind::Interrupted {
                        shared.lock().last_error = Some(e.to_string());
                        break;
                    }
                }
            }
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => {
                shared.lock().last_error = Some(e.to_string());
                break;
            }
        }
    }
    shared.stop();
    for worker in workers {
        let _ = worker.join();
    }
}
#[cfg(test)]
mod tests;
