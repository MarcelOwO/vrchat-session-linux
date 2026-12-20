//! Native keepalive thread. Preserves the current Linux 100ms read/500ms reply
//! policy; this policy has not been established as original Windows timing.
use crate::{sys::Kernel, Device, Error, Kind, Result};
use sranipal_core::hid;
use std::{
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Condvar, Mutex,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

/// Transport methods run only on the worker thread after start. Clocks share
/// the epoch of read deadlines. No caller callbacks or Python execution needed.
pub trait Transport: Send + 'static {
    fn now(&mut self) -> Result<f64>;
    fn read(&mut self, deadline: f64) -> Result<Option<Vec<u8>>>;
    fn send(&mut self, report: &[u8]) -> Result<()>;
    fn close(&mut self) -> Result<()>;
}
pub type SharedDevice<K> = Arc<Mutex<Option<Device<K>>>>;
pub struct DeviceTransport<K: Kernel> {
    pub device: SharedDevice<K>,
}
impl<K: Kernel + 'static> DeviceTransport<K> {
    /// Transfer ownership into a fresh cell, or share the existing owner. Old
    /// callers cannot close a transferred fd even if they cached the old cell.
    pub fn from_shared(device: SharedDevice<K>, own: bool) -> Result<Self> {
        let mut guard = device.lock().map_err(|_| Error::new(Kind::WorkerPanic))?;
        if !guard.as_ref().is_some_and(Device::is_open) {
            return Err(Error::new(Kind::State));
        }
        let selected = if own {
            Arc::new(Mutex::new(guard.take()))
        } else {
            device.clone()
        };
        Ok(Self { device: selected })
    }
    fn with<T>(&mut self, f: impl FnOnce(&mut Device<K>) -> Result<T>) -> Result<T> {
        let mut guard = self
            .device
            .lock()
            .map_err(|_| Error::new(Kind::WorkerPanic))?;
        f(guard.as_mut().ok_or_else(|| Error::new(Kind::State))?)
    }
}
impl<K: Kernel + 'static> Transport for DeviceTransport<K> {
    fn now(&mut self) -> Result<f64> {
        self.with(|d| d.monotonic())
    }
    fn read(&mut self, deadline: f64) -> Result<Option<Vec<u8>>> {
        self.with(|d| d.read(deadline))
    }
    fn send(&mut self, report: &[u8]) -> Result<()> {
        self.with(|d| d.send_feature(report))
    }
    fn close(&mut self) -> Result<()> {
        // A panic in a syscall adapter must not prevent eventual fd retirement.
        let mut guard = self.device.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(mut device) = guard.take() {
            device.close()?;
        }
        Ok(())
    }
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum State {
    New = 0,
    Running = 1,
    Failed = 2,
    Stopped = 3,
}
#[derive(Clone, Debug)]
pub struct Snapshot {
    pub state: State,
    pub ready: bool,
    pub done: bool,
    pub started: bool,
    pub joined: bool,
    pub stop_requested: bool,
    pub error: Option<Error>,
    pub valid: u64,
    pub ignored: u64,
    pub requests: u64,
    pub responses: u64,
    pub codes: [u64; 256],
}
impl Default for Snapshot {
    fn default() -> Self {
        Self {
            state: State::New,
            ready: false,
            done: false,
            started: false,
            joined: false,
            stop_requested: false,
            error: None,
            valid: 0,
            ignored: 0,
            requests: 0,
            responses: 0,
            codes: [0; 256],
        }
    }
}
struct Shared {
    snapshot: Mutex<Snapshot>,
    changed: Condvar,
    stop: AtomicBool,
}
impl Shared {
    fn update(&self, f: impl FnOnce(&mut Snapshot)) {
        let mut s = self.snapshot.lock().unwrap_or_else(|e| e.into_inner());
        f(&mut s);
        self.changed.notify_all();
    }
    fn check_snapshot(s: &Snapshot) -> Result<()> {
        if s.state == State::Failed {
            return Err(s.error.unwrap_or_else(|| Error::new(Kind::WorkerPanic)));
        }
        if s.state != State::Running {
            return Err(Error::new(Kind::State));
        }
        Ok(())
    }
    fn wait(&self, timeout: Duration, ready: bool) -> Result<()> {
        let deadline = Instant::now()
            .checked_add(timeout)
            .ok_or_else(|| Error::new(Kind::Invalid))?;
        let mut s = self.snapshot.lock().unwrap_or_else(|e| e.into_inner());
        loop {
            if ready && (!s.started || s.joined) {
                return Err(Error::new(Kind::State));
            }
            if if ready { s.ready } else { s.done } {
                return if ready {
                    Self::check_snapshot(&s)
                } else {
                    Ok(())
                };
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(Error::new(Kind::Timeout));
            }
            s = self
                .changed
                .wait_timeout(s, remaining)
                .unwrap_or_else(|e| e.into_inner())
                .0;
        }
    }
}
struct Control {
    thread: Option<JoinHandle<()>>,
    owns_transport: bool,
}
pub struct Worker<T: Transport> {
    transport: Arc<Mutex<T>>,
    shared: Arc<Shared>,
    control: Mutex<Control>,
    serial: Vec<u8>,
    request_status: bool,
}
fn clock<T: Transport>(transport: &mut T) -> Result<f64> {
    let now = transport.now()?;
    if !now.is_finite() {
        return Err(Error::new(Kind::Invalid));
    }
    Ok(now)
}
fn run_loop<T: Transport>(
    transport: &mut T,
    shared: &Shared,
    serial: &[u8],
    request_status: bool,
) -> Result<()> {
    if request_status {
        transport.send(&hid::status_request())?;
        shared.update(|s| s.requests = s.requests.saturating_add(1));
    }
    shared.update(|s| s.ready = true);
    let mut next_send = 0.0;
    while !shared.stop.load(Ordering::Acquire) {
        let deadline = clock(transport)? + 0.1;
        let Some(report) = transport.read(deadline)? else {
            continue;
        };
        let (status, _) = match hid::status(&report) {
            Ok(v) => v,
            Err(_) => {
                shared.update(|s| s.ignored = s.ignored.saturating_add(1));
                continue;
            }
        };
        shared.update(|s| {
            s.valid = s.valid.saturating_add(1);
            s.codes[status as usize] = s.codes[status as usize].saturating_add(1);
        });
        if clock(transport)? >= next_send && !shared.stop.load(Ordering::Acquire) {
            transport.send(&hid::keepalive(serial, &report)?)?;
            shared.update(|s| s.responses = s.responses.saturating_add(1));
            next_send = clock(transport)? + 0.5;
        }
    }
    Ok(())
}
fn run<T: Transport>(
    transport: Arc<Mutex<T>>,
    shared: Arc<Shared>,
    serial: Vec<u8>,
    request_status: bool,
    own: bool,
) {
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        let mut t = transport.lock().unwrap_or_else(|e| e.into_inner());
        run_loop(&mut *t, &shared, &serial, request_status)
    }))
    .unwrap_or_else(|_| Err(Error::new(Kind::WorkerPanic)));
    let cleanup = if own {
        catch_unwind(AssertUnwindSafe(|| {
            transport.lock().unwrap_or_else(|e| e.into_inner()).close()
        }))
        .unwrap_or_else(|_| Err(Error::new(Kind::WorkerPanic)))
    } else {
        Ok(())
    };
    // Preserve the first I/O failure, including its input/output classification.
    let error = outcome.err().or_else(|| cleanup.err());
    shared.update(|s| {
        s.error = error;
        s.state = if error.is_some() {
            State::Failed
        } else {
            State::Stopped
        };
        s.ready = true;
        s.done = true;
    });
}
impl<T: Transport> Worker<T> {
    pub fn new(
        transport: T,
        serial: &[u8],
        request_status: bool,
        own_transport: bool,
    ) -> Result<Self> {
        hid::challenge_crc(serial, &[0, 0])?;
        Ok(Self {
            transport: Arc::new(Mutex::new(transport)),
            shared: Arc::new(Shared {
                snapshot: Mutex::new(Snapshot::default()),
                changed: Condvar::new(),
                stop: AtomicBool::new(false),
            }),
            control: Mutex::new(Control {
                thread: None,
                owns_transport: own_transport,
            }),
            serial: serial.to_vec(),
            request_status,
        })
    }
    pub fn start(&self) -> Result<()> {
        self.start_with(|job| {
            thread::Builder::new()
                .name("sranipal-hid-keepalive".into())
                .spawn(job)
        })
    }
    fn start_with(
        &self,
        spawn: impl FnOnce(Box<dyn FnOnce() + Send>) -> std::io::Result<JoinHandle<()>>,
    ) -> Result<()> {
        let mut c = self.control.lock().unwrap_or_else(|e| e.into_inner());
        if self.snapshot().state != State::New || self.shared.stop.load(Ordering::Acquire) {
            return Err(Error::new(Kind::State));
        }
        self.shared.update(|s| {
            s.state = State::Running;
            s.started = true;
        });
        let transport = self.transport.clone();
        let shared = self.shared.clone();
        let serial = self.serial.clone();
        let request = self.request_status;
        let own = c.owns_transport;
        match spawn(Box::new(move || {
            run(transport, shared, serial, request, own)
        })) {
            Ok(handle) => {
                c.thread = Some(handle);
                c.owns_transport = false;
                Ok(())
            }
            Err(e) => {
                let error = Error::io(e);
                self.shared.update(|s| {
                    s.state = State::Failed;
                    s.started = false;
                    s.error = Some(error);
                });
                Err(error)
            }
        }
    }
    pub fn snapshot(&self) -> Snapshot {
        let mut s = self
            .shared
            .snapshot
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        s.stop_requested = self.shared.stop.load(Ordering::Acquire);
        s
    }
    pub fn check(&self) -> Result<()> {
        Shared::check_snapshot(&self.snapshot())
    }
    pub fn wait_ready(&self, timeout: Duration) -> Result<()> {
        self.shared.wait(timeout, true)
    }
    pub fn request_stop(&self) {
        self.shared.stop.store(true, Ordering::Release);
        self.shared.changed.notify_all();
    }
    pub fn stop(&self, timeout: Duration) -> Result<()> {
        self.request_stop();
        {
            let mut c = self.control.lock().unwrap_or_else(|e| e.into_inner());
            if c.thread.is_none() {
                let result = self.close_unstarted(&mut c);
                self.shared.update(|s| {
                    if s.state == State::New {
                        s.state = State::Stopped;
                    }
                    s.done = true;
                    s.joined = true;
                    if let Err(e) = result {
                        if s.error.is_none() {
                            s.error = Some(e);
                            s.state = State::Failed;
                        }
                    }
                });
                return result;
            }
        }
        self.shared.wait(timeout, false)?;
        let mut c = self.control.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(handle) = c.thread.take() {
            if handle.join().is_err() {
                self.shared.update(|s| {
                    s.state = State::Failed;
                    s.error = Some(Error::new(Kind::WorkerPanic));
                });
            }
        }
        self.shared.update(|s| s.joined = true);
        Ok(())
    }
    fn close_unstarted(&self, c: &mut Control) -> Result<()> {
        if c.owns_transport {
            c.owns_transport = false;
            catch_unwind(AssertUnwindSafe(|| {
                self.transport
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .close()
            }))
            .unwrap_or_else(|_| Err(Error::new(Kind::WorkerPanic)))?;
        }
        Ok(())
    }
}
impl<T: Transport> Drop for Worker<T> {
    fn drop(&mut self) {
        self.request_stop();
        let mut c = self.control.lock().unwrap_or_else(|e| e.into_inner());
        // A running thread owns its cleanup and retains transport storage. Drop
        // only detaches the join handle; it must never close in-flight I/O.
        if c.thread.is_none() {
            let _ = self.close_unstarted(&mut c);
        }
    }
}

#[cfg(test)]
mod tests;
