use crate::{abi, sys::Kernel, timeout, Error, Kind, Result};
use std::{cell::UnsafeCell, collections::VecDeque, ffi::c_void};
pub const BYTES: usize = 16384;
pub const DEPTH: usize = 4;
struct Slot {
    urb: Box<UnsafeCell<abi::Urb>>,
    buffer: Box<UnsafeCell<[u8; BYTES]>>,
}
// SAFETY: allocations never move, are owned by one Device, and native handle calls
// serialize access. Kernel may write cells, but Rust reads only after reap.
unsafe impl Send for Slot {}
impl Slot {
    fn new() -> Self {
        let buffer = Box::new(UnsafeCell::new([0; BYTES]));
        let urb = abi::Urb {
            typ: 3,
            endpoint: 0x83,
            buffer: buffer.get().cast(),
            buffer_length: BYTES as i32,
            ..Default::default()
        };
        Self {
            urb: Box::new(UnsafeCell::new(urb)),
            buffer,
        }
    }
    fn address(&self) -> *mut c_void {
        self.urb.get().cast()
    }
}
#[derive(Default, Debug, Clone, Copy, PartialEq, Eq)]
pub struct Stats {
    pub transfers: u64,
    pub bytes: u64,
    pub timeouts: u64,
}
pub(crate) struct Queue {
    slots: [Slot; DEPTH],
    order: VecDeque<usize>,
    completed: [bool; DEPTH],
    tail: Vec<u8>,
    tail_at: usize,
    pub stats: Stats,
}
impl Queue {
    pub fn new() -> Self {
        Self {
            slots: std::array::from_fn(|_| Slot::new()),
            order: VecDeque::with_capacity(DEPTH),
            completed: [false; DEPTH],
            tail: Vec::new(),
            tail_at: 0,
            stats: Stats::default(),
        }
    }
    fn submit<K: Kernel>(&mut self, k: &mut K, fd: i32, index: usize) -> Result<()> {
        let slot = &self.slots[index];
        // Only called before first submit or after this exact URB has been reaped.
        unsafe {
            (*slot.urb.get()).status = 0;
            (*slot.urb.get()).actual_length = 0;
            k.ioctl(fd, abi::SUBMIT, slot.address())
        }
        .map_err(Error::io)?;
        self.order.push_back(index);
        Ok(())
    }
    pub fn start<K: Kernel>(&mut self, k: &mut K, fd: i32) -> Result<()> {
        for i in 0..DEPTH {
            self.submit(k, fd, i)?;
        }
        Ok(())
    }
    fn reap<K: Kernel>(&mut self, k: &mut K, fd: i32) -> Result<()> {
        let mut address = std::ptr::null_mut::<c_void>();
        unsafe { k.ioctl(fd, abi::REAP, (&mut address as *mut *mut c_void).cast()) }
            .map_err(Error::io)?;
        let index = self
            .slots
            .iter()
            .position(|s| s.address() == address)
            .ok_or_else(|| Error::io_code(libc::EIO))?;
        if self.completed[index] || !self.order.contains(&index) {
            return Err(Error::io_code(libc::EIO));
        }
        self.completed[index] = true;
        Ok(())
    }
    pub fn read<K: Kernel>(
        &mut self,
        k: &mut K,
        fd: i32,
        limit: usize,
        deadline: Option<f64>,
    ) -> Result<Option<Vec<u8>>> {
        if self.tail_at < self.tail.len() {
            return Ok(Some(self.take_tail(limit)));
        }
        let first = *self
            .order
            .front()
            .ok_or_else(|| Error::io_code(libc::EIO))?;
        while !self.completed[first] {
            let wait = match deadline {
                Some(until) => timeout(k, until)?,
                None => 0,
            };
            let flags = match k.poll(fd, wait) {
                Ok(v) => v,
                Err(e) if e.raw_os_error() == Some(libc::EINTR) => {
                    if deadline.is_none() {
                        return Ok(None);
                    }
                    continue;
                }
                Err(e) => return Err(Error::io(e)),
            };
            if flags == 0 {
                if deadline.is_some() {
                    self.stats.timeouts = self.stats.timeouts.saturating_add(1);
                }
                return Ok(None);
            }
            if flags & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL) != 0 {
                return Err(Error::io_code(libc::ENODEV));
            }
            if flags & libc::POLLOUT != 0 {
                match self.reap(k, fd) {
                    Err(e)
                        if e.kind == Kind::Io && [libc::EINTR, libc::EAGAIN].contains(&e.errno) =>
                    {
                        if deadline.is_none() {
                            return Ok(None);
                        }
                        continue;
                    }
                    other => other?,
                }
            } else if deadline.is_none() {
                return Ok(None);
            }
        }
        self.order.pop_front();
        self.completed[first] = false;
        // Kernel has returned this exact address. No pending write remains to it.
        let urb = unsafe { &*self.slots[first].urb.get() };
        if urb.status != 0 {
            return Err(Error::io_code(if urb.status < 0 {
                urb.status.checked_neg().unwrap_or(libc::EIO)
            } else {
                libc::EIO
            }));
        }
        if !(0..=BYTES as i32).contains(&urb.actual_length) {
            return Err(Error::io_code(libc::EIO));
        }
        let size = urb.actual_length as usize;
        let data = unsafe {
            std::slice::from_raw_parts(self.slots[first].buffer.get().cast::<u8>(), size)
        }
        .to_vec();
        self.submit(k, fd, first)?;
        self.stats.transfers = self.stats.transfers.saturating_add(1);
        self.stats.bytes = self.stats.bytes.saturating_add(size as u64);
        self.tail = data;
        self.tail_at = 0;
        Ok(Some(self.take_tail(limit)))
    }
    fn take_tail(&mut self, limit: usize) -> Vec<u8> {
        let end = (self.tail_at + limit).min(self.tail.len());
        let out = self.tail[self.tail_at..end].to_vec();
        self.tail_at = end;
        out
    }
    pub fn stop<K: Kernel>(&mut self, k: &mut K, fd: i32, deadline: f64) -> Result<()> {
        for i in &self.order {
            if !self.completed[*i] {
                timeout(k, deadline)?;
                match unsafe { k.ioctl(fd, abi::DISCARD, self.slots[*i].address()) } {
                    Err(e) if e.raw_os_error() == Some(libc::EINVAL) => (),
                    other => {
                        other.map_err(Error::io)?;
                    }
                }
            }
        }
        while self.order.iter().any(|i| !self.completed[*i]) {
            timeout(k, deadline)?;
            match self.reap(k, fd) {
                Err(e) if e.kind == Kind::Io && e.errno == libc::EINTR => continue,
                other => other?,
            }
        }
        self.order.clear();
        self.completed.fill(false);
        self.tail.clear();
        self.tail_at = 0;
        Ok(())
    }
}
