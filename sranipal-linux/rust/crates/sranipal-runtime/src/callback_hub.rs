//! ViveSR hosted module callback delivery. Each publisher frames its fields
//! once. Subscriber cursors share the most recent 16 packets and skip only
//! events displaced before that subscriber can read them.
use std::{
    collections::VecDeque,
    io::{self, IoSlice},
    os::fd::{AsRawFd, BorrowedFd},
    sync::{Arc, Condvar, Mutex, MutexGuard},
    time::{Duration, Instant},
};

mod file_peer;
pub use file_peer::{serve_file_callback, FileCallbackState};

const DEPTH: usize = 16;
const PEER_CHECK: Duration = Duration::from_millis(50);
const IO_TIMEOUT: Duration = Duration::from_secs(1);
const SUB: [u8; 8] = *b"\0SP\0\0!\0\0";
const PUB: [u8; 8] = *b"\0SP\0\0 \0\0";

// Arc<Vec<u8>> keeps the original packet allocation. Converting the vector
// into Arc<[u8]> would allocate and copy the image a second time.
type Packet = Arc<Vec<u8>>;

#[derive(Default)]
struct History {
    ring: VecDeque<Packet>,
    next: u64,
    generation: u64,
    readers: usize,
    retired: bool,
}

pub struct CallbackHub {
    kind: i32,
    sizes: &'static [usize],
    history: Mutex<History>,
    changed: Condvar,
}

enum Event {
    Idle,
    Closed,
    Frame(u64, Packet),
}

impl CallbackHub {
    pub fn new(kind: i32) -> io::Result<Self> {
        let sizes = crate::master_wire::field_sizes(kind).ok_or_else(|| {
            io::Error::new(io::ErrorKind::InvalidInput, "unknown callback module")
        })?;
        Ok(Self {
            kind,
            sizes,
            history: Mutex::new(History {
                ring: VecDeque::with_capacity(DEPTH),
                ..Default::default()
            }),
            changed: Condvar::new(),
        })
    }

    fn lock(&self) -> MutexGuard<'_, History> {
        self.history.lock().expect("callback history poisoned")
    }

    pub fn publish(&self, fields: &[&[u8]]) -> io::Result<()> {
        if fields.len() != self.sizes.len()
            || fields
                .iter()
                .zip(self.sizes)
                .enumerate()
                .any(|(index, (field, &size))| {
                    field.len() != size && !(self.kind == 11 && index == 0 && field.is_empty())
                })
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid callback field layout",
            ));
        }

        let mut h = self.lock();
        if h.retired {
            return Err(io::Error::new(
                io::ErrorKind::BrokenPipe,
                "callback module retired",
            ));
        }
        let next = h
            .next
            .checked_add(1)
            .ok_or_else(|| io::Error::other("callback sequence exhausted"))?;
        let payload: usize = self.sizes.iter().sum();
        let mut bytes = Vec::with_capacity(8 + payload);
        bytes.extend((payload as u64).to_be_bytes());
        for (field, &size) in fields.iter().zip(self.sizes) {
            if field.is_empty() {
                bytes.resize(bytes.len() + size, 0);
            } else {
                bytes.extend_from_slice(field);
            }
        }

        if h.readers == 0 {
            h.ring.clear(); // late subscribers see exactly the latest snapshot
        } else if h.ring.len() == DEPTH {
            h.ring.pop_front();
        }
        h.ring.push_back(Arc::new(bytes));
        h.next = next;
        self.changed.notify_all();
        Ok(())
    }

    /// Drop queued events from the previous output lifetime. Connected readers
    /// remain eligible for later frames from this module.
    pub fn invalidate(&self) {
        let mut h = self.lock();
        h.ring.clear();
        if let Some(generation) = h.generation.checked_add(1) {
            h.generation = generation;
        } else {
            h.retired = true;
        }
        self.changed.notify_all();
    }

    /// Permanently retire this module identity and wake its subscribers.
    pub fn retire(&self) {
        let mut h = self.lock();
        h.retired = true;
        h.ring.clear();
        self.changed.notify_all();
    }

    pub fn serve(&self, fd: BorrowedFd<'_>) -> io::Result<()> {
        self.serve_if(fd, || true)
    }

    /// Serve an accepted connected stream, leaving ownership and FD flags with
    /// its caller. The caller closes the stream after this function returns.
    /// The host may check device readiness without the hub holding any locks.
    pub fn serve_if(&self, fd: BorrowedFd<'_>, ready: impl Fn() -> bool) -> io::Result<()> {
        if !handshake(fd, || !self.lock().retired)? {
            return Ok(());
        }
        let Some(mut reader) = self.subscribe() else {
            return Ok(());
        };
        if self.send(fd, &PUB, None)? != Delivery::Complete {
            return Ok(());
        }

        while poll(fd, libc::POLLIN, Duration::ZERO)? == 0 {
            match reader.read() {
                Event::Closed => break,
                Event::Idle => (),
                Event::Frame(generation, packet) => {
                    if ready() && self.send(fd, &packet, Some(generation))? == Delivery::Closed {
                        break;
                    }
                }
            }
        }
        Ok(())
    }

    fn subscribe(&self) -> Option<Reader<'_>> {
        let mut h = self.lock();
        if h.retired {
            return None;
        }
        let cursor = if h.ring.is_empty() {
            h.next
        } else {
            h.next - 1
        };
        h.readers += 1;
        Some(Reader { hub: self, cursor })
    }

    fn send(
        &self,
        fd: BorrowedFd<'_>,
        data: &[u8],
        generation: Option<u64>,
    ) -> io::Result<Delivery> {
        send_segments(fd, &mut [IoSlice::new(data)], || {
            let h = self.lock();
            if h.retired {
                Some(Delivery::Closed)
            } else if generation.is_some_and(|epoch| epoch != h.generation) {
                Some(Delivery::Obsolete)
            } else {
                None
            }
        })
    }
}

fn handshake(fd: BorrowedFd<'_>, mut alive: impl FnMut() -> bool) -> io::Result<bool> {
    let mut hello = [0u8; 8];
    let mut used = 0;
    let deadline = Instant::now() + IO_TIMEOUT;
    while used < hello.len() {
        if !alive() {
            return Ok(false);
        }
        let wait = timeout(deadline)?;
        let room = &mut hello[used..];
        // room is writable and the fd remains borrowed for the whole call.
        let n = unsafe {
            libc::recv(
                fd.as_raw_fd(),
                room.as_mut_ptr().cast(),
                room.len(),
                libc::MSG_DONTWAIT,
            )
        };
        if n > 0 {
            used += n as usize;
        } else if n == 0 {
            return Ok(false);
        } else {
            let error = io::Error::last_os_error();
            match error.kind() {
                io::ErrorKind::Interrupted => (),
                io::ErrorKind::WouldBlock => {
                    poll(fd, libc::POLLIN, wait)?;
                }
                io::ErrorKind::ConnectionReset => return Ok(false),
                _ => return Err(error),
            }
        }
    }
    if hello != SUB {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid callback SUB handshake",
        ));
    }
    Ok(true)
}

// Preserve the caller's socket flags. A length header and its payload can
// share a single sendmsg without assembling a second full camera image.
fn send_segments(
    fd: BorrowedFd<'_>,
    mut segments: &mut [IoSlice<'_>],
    mut cancel: impl FnMut() -> Option<Delivery>,
) -> io::Result<Delivery> {
    let mut started = false;
    let deadline = Instant::now() + IO_TIMEOUT;
    while !segments.is_empty() {
        if let Some(reason) = cancel() {
            // Once part of a frame is on the wire, a new frame would be
            // interpreted as the missing tail by the subscriber.
            return Ok(if started { Delivery::Closed } else { reason });
        }
        let wait = timeout(deadline)?;
        // IoSlice is ABI-compatible with Unix iovec. sendmsg only reads
        // the borrowed segments during this call and never signals SIGPIPE.
        let mut msg = unsafe { std::mem::zeroed::<libc::msghdr>() };
        msg.msg_iov = segments.as_ptr().cast_mut().cast();
        msg.msg_iovlen = segments.len();
        let n = unsafe {
            libc::sendmsg(
                fd.as_raw_fd(),
                &msg,
                libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL,
            )
        };
        if n > 0 {
            started = true;
            IoSlice::advance_slices(&mut segments, n as usize);
        } else if n == 0 {
            return Ok(Delivery::Closed);
        } else {
            let error = io::Error::last_os_error();
            match error.kind() {
                io::ErrorKind::Interrupted => (),
                io::ErrorKind::WouldBlock => {
                    let events = poll(fd, libc::POLLOUT | libc::POLLIN, wait)?;
                    if events & !libc::POLLOUT != 0 {
                        return Ok(Delivery::Closed);
                    }
                }
                io::ErrorKind::BrokenPipe
                | io::ErrorKind::ConnectionReset
                | io::ErrorKind::NotConnected => return Ok(Delivery::Closed),
                _ => return Err(error),
            }
        }
    }
    Ok(Delivery::Complete)
}

#[derive(PartialEq, Eq)]
enum Delivery {
    Complete,
    Obsolete,
    Closed,
}

struct Reader<'a> {
    hub: &'a CallbackHub,
    cursor: u64,
}

impl Reader<'_> {
    fn read(&mut self) -> Event {
        let mut h = self.hub.lock();
        if !h.retired && (self.cursor == h.next || h.ring.is_empty()) {
            h = self
                .hub
                .changed
                .wait_timeout(h, PEER_CHECK)
                .expect("callback history poisoned")
                .0;
        }
        if h.retired {
            return Event::Closed;
        }
        let first = h.next - h.ring.len() as u64;
        self.cursor = self.cursor.max(first);
        if self.cursor == h.next {
            return Event::Idle;
        }
        let packet = Arc::clone(&h.ring[(self.cursor - first) as usize]);
        self.cursor += 1;
        Event::Frame(h.generation, packet)
    }
}

impl Drop for Reader<'_> {
    fn drop(&mut self) {
        let mut h = self.hub.lock();
        h.readers -= 1;
        if h.readers == 0 && h.ring.len() > 1 {
            let old = h.ring.len() - 1;
            h.ring.drain(..old);
        }
    }
}

fn timeout(deadline: Instant) -> io::Result<Duration> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "callback peer timed out",
        ));
    }
    Ok(remaining.min(PEER_CHECK))
}

fn poll(fd: BorrowedFd<'_>, events: i16, wait: Duration) -> io::Result<i16> {
    let mut entry = libc::pollfd {
        fd: fd.as_raw_fd(),
        events,
        revents: 0,
    };
    let milliseconds = wait.as_nanos().div_ceil(1_000_000) as i32;
    // entry is a single valid pollfd. Callers enforce an absolute deadline.
    let n = unsafe { libc::poll(&mut entry, 1, milliseconds) };
    if n < 0 {
        let error = io::Error::last_os_error();
        if error.kind() == io::ErrorKind::Interrupted {
            return Ok(0);
        }
        return Err(error);
    }
    Ok(entry.revents)
}

#[cfg(test)]
mod tests;
