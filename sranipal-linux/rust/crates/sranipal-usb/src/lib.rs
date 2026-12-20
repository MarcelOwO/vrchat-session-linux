//! Linux x86-64 usbfs acquisition and read-only discovery of USB/HID sysfs entries.
//! The owner closes its fd before freeing any storage still retained by usbfs.
#[cfg(not(all(target_os = "linux", target_arch = "x86_64")))]
compile_error!("sranipal-usb supports Linux x86-64 only");
pub mod abi;
pub mod discovery;
mod queue;
pub mod sys;
pub use queue::Stats;
pub use sranipal_core::usb::Profile;
use sranipal_core::{time_sync, usb};
use std::{ffi::CString, io};
use sys::Kernel;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(i32)]
pub enum Kind {
    Invalid = 10,
    State = 11,
    Io = 12,
    Deadline = 13,
    LegacyNotSubmitted = 14,
    PartialWrite = 15,
    Protocol = 16,
    Disconnected = 17,
    NodeMissing = 18,
    Permission = 19,
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Error {
    pub kind: Kind,
    pub errno: i32,
}
pub type Result<T> = std::result::Result<T, Error>;
impl Error {
    fn new(kind: Kind) -> Self {
        Self { kind, errno: 0 }
    }
    fn io(error: io::Error) -> Self {
        Self::io_code(error.raw_os_error().unwrap_or(libc::EIO))
    }
    fn io_code(errno: i32) -> Self {
        Self {
            kind: Kind::Io,
            errno,
        }
    }
    fn disconnect(mut self) -> Self {
        if self.kind == Kind::Io
            && [libc::ENODEV, libc::ENXIO, libc::ESHUTDOWN].contains(&self.errno)
        {
            self.kind = Kind::Disconnected;
        }
        self
    }
    fn partial() -> Self {
        Self {
            kind: Kind::PartialWrite,
            errno: libc::EIO,
        }
    }
}
impl From<usb::Error> for Error {
    fn from(error: usb::Error) -> Self {
        Self::new(match error {
            usb::Error::State | usb::Error::Exhausted => Kind::State,
            usb::Error::Channel => Kind::Invalid,
            _ => Kind::Protocol,
        })
    }
}
fn timeout<K: Kernel>(kernel: &K, deadline: f64) -> Result<u32> {
    if !deadline.is_finite() {
        return Err(Error::new(Kind::Invalid));
    }
    let now = kernel.now().map_err(Error::io)?;
    if !now.is_finite() {
        return Err(Error::io_code(libc::EIO));
    }
    let remaining = deadline - now;
    if remaining <= 0.0 {
        return Err(Error::new(Kind::Deadline));
    }
    Ok((remaining * 1000.0).ceil().clamp(1.0, 60000.0) as u32)
}
fn valid_node(node: &str) -> bool {
    let Some(tail) = node.strip_prefix("/dev/bus/usb/") else {
        return false;
    };
    tail.len() == 7
        && tail.as_bytes()[3] == b'/'
        && tail
            .bytes()
            .enumerate()
            .all(|(i, b)| i == 3 || b.is_ascii_digit())
}
fn topology_syntax(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 64
        && s.is_ascii()
        && s.bytes()
            .all(|b| b.is_ascii_digit() || b == b'-' || b == b'.')
}
/// Tracker clock profile already selected by the caller.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ClockMethod {
    Ctrl1,
    Legacy,
}

pub struct Device<K: Kernel> {
    kernel: K,
    fd: Option<i32>,
    claimed: bool,
    profile: Profile,
    startup: usb::Startup,
    queue: Option<queue::Queue>,
}
impl<K: Kernel> Device<K> {
    pub fn open(
        kernel: K,
        node: &str,
        profile: Profile,
        expected_topology: Option<&str>,
    ) -> Result<Self> {
        if !valid_node(node) || expected_topology.is_some_and(|s| !topology_syntax(s)) {
            return Err(Error::new(Kind::Invalid));
        }
        let mut owner = Self {
            kernel,
            fd: None,
            claimed: false,
            profile,
            startup: usb::Startup::default(),
            queue: None,
        };
        let node = CString::new(node).map_err(|_| Error::new(Kind::Invalid))?;
        let fd = owner.kernel.open(&node).map_err(|e| {
            let mut e = Error::io(e).disconnect();
            if e.errno == libc::ENOENT {
                e.kind = Kind::NodeMissing;
            }
            if [libc::EACCES, libc::EPERM].contains(&e.errno) {
                e.kind = Kind::Permission;
            }
            e
        })?;
        owner.fd = Some(fd);
        // From this point Drop closes even on a failed validation or claim.
        owner
            .acquire(expected_topology)
            .map_err(Error::disconnect)?;
        Ok(owner)
    }
    fn acquire(&mut self, expected: Option<&str>) -> Result<()> {
        let fd = self.fd()?;
        if !self.kernel.usb_node(fd).map_err(Error::io)? {
            return Err(Error::new(Kind::Invalid));
        }
        usb::descriptor(&self.kernel.descriptor(fd).map_err(Error::io)?)
            .map_err(|_| Error::new(Kind::Invalid))?;
        if let Some(expected) = expected {
            let mut record = [0u8; 24];
            // SAFETY: CONNINFO_EX writes exactly the size encoded in the ioctl.
            unsafe {
                self.kernel
                    .ioctl(fd, abi::CONNECTION, record.as_mut_ptr().cast())
            }
            .map_err(Error::io)?;
            if usb::topology(&record).map_err(|_| Error::new(Kind::Invalid))? != expected {
                return Err(Error::new(Kind::Invalid));
            }
        }
        let mut interface = 0u32;
        unsafe {
            self.kernel
                .ioctl(fd, abi::CLAIM, (&mut interface as *mut u32).cast())
        }
        .map_err(Error::io)?;
        self.claimed = true;
        Ok(())
    }
    fn fd(&self) -> Result<i32> {
        self.fd.ok_or_else(|| Error::new(Kind::State))
    }
    pub fn is_open(&self) -> bool {
        self.fd.is_some()
    }
    pub fn startup_status(&self) -> [u32; 4] {
        self.startup.snapshot()
    }
    pub fn queue_status(&self) -> Option<Stats> {
        self.queue.as_ref().map(|q| q.stats)
    }
    fn control(&mut self, setup: [u8; 8], data: &mut [u8], wait: u32) -> Result<usize> {
        let fd = self.fd()?;
        let length = u16::from_le_bytes([setup[6], setup[7]]);
        if length as usize != data.len() {
            return Err(Error::new(Kind::Invalid));
        }
        let mut transfer = abi::Control {
            typ: setup[0],
            request: setup[1],
            value: u16::from_le_bytes([setup[2], setup[3]]),
            index: u16::from_le_bytes([setup[4], setup[5]]),
            length,
            timeout: wait,
            data: if data.is_empty() {
                std::ptr::null_mut()
            } else {
                data.as_mut_ptr().cast()
            },
        };
        let count = unsafe {
            self.kernel.ioctl(
                fd,
                abi::CONTROL,
                (&mut transfer as *mut abi::Control).cast(),
            )
        }
        .map_err(Error::io)?;
        if count < 0 {
            return Err(Error::io_code(libc::EIO));
        }
        Ok(count as usize)
    }
    /// Returns the validated raw response. Metadata is parsed before success.
    pub fn read_info(&mut self, deadline: f64) -> Result<Vec<u8>> {
        self.fd()?;
        let wait = timeout(&self.kernel, deadline)?;
        let mut response = vec![0; 512];
        let count = self
            .control(usb::setup(2, 0)?, &mut response, wait)
            .map_err(Error::disconnect)?;
        if count > response.len() {
            return Err(Error::io_code(libc::EIO));
        }
        response.truncate(count);
        usb::device_info(&response, self.profile)?;
        Ok(response)
    }
    pub fn query_info(&mut self, deadline: f64) -> Result<Vec<u8>> {
        self.fd()?;
        self.startup.query_check()?;
        let wait = timeout(&self.kernel, deadline)?;
        self.startup.query_begin()?;
        let mut request = usb::info_request();
        if self.control(usb::setup(1, 0)?, &mut request, wait)? != request.len() {
            return Err(Error::partial());
        }
        let response = self.read_info(deadline)?;
        self.startup.query_complete()?;
        Ok(response)
    }
    pub fn clock_ctrl1(&mut self, deadline: f64) -> Result<u64> {
        self.fd()?;
        let wait = timeout(&self.kernel, deadline)?;
        let mut raw = [0u8; 8];
        let setup = time_sync::setup(1).unwrap();
        if self
            .control(setup, &mut raw, wait)
            .map_err(Error::disconnect)?
            != 8
        {
            return Err(Error::io_code(libc::EIO));
        }
        Ok(time_sync::decode_ctrl1(&raw).unwrap())
    }
    /// 2 legacy, 3 ctrl1. A failed probe is never repeated on this owner.
    pub fn probe_clock(&mut self, deadline: f64) -> Result<u32> {
        self.fd()?;
        self.startup.probe_begin()?;
        let method = match self.clock_ctrl1(deadline) {
            Ok(_) => 3,
            Err(e)
                if e.kind == Kind::Io
                    && [libc::EPIPE, libc::EOPNOTSUPP, libc::ENOSYS].contains(&e.errno) =>
            {
                2
            }
            Err(e) => return Err(e),
        };
        self.startup.probe_complete(method)?;
        Ok(method)
    }
    pub fn clock_legacy(&mut self, deadline: f64) -> Result<u64> {
        self.fd()?;
        let wait = timeout(&self.kernel, deadline).map_err(|e| {
            if e.kind == Kind::Deadline {
                Error::new(Kind::LegacyNotSubmitted)
            } else {
                e
            }
        })?;
        let mut request = time_sync::legacy_request();
        if self.control(time_sync::setup(2).unwrap(), &mut request, wait)? != 22 {
            return Err(Error::partial());
        }
        let wait = timeout(&self.kernel, deadline).map_err(|e| {
            if e.kind == Kind::Deadline {
                Error::io_code(libc::ETIMEDOUT)
            } else {
                e
            }
        })?;
        let mut raw = [0u8; 22];
        if self
            .control(time_sync::setup(3).unwrap(), &mut raw, wait)
            .map_err(Error::disconnect)?
            != 22
        {
            return Err(Error::io_code(libc::EIO));
        }
        Ok(time_sync::decode_legacy(&raw).unwrap())
    }
    /// Host timestamps bracket the complete existing transfer, including the
    /// legacy OUT/IN pair. An unsuccessful exchange never yields a sample.
    pub fn clock_sample(
        &mut self,
        method: ClockMethod,
        deadline: f64,
    ) -> Result<time_sync::Sample> {
        self.fd()?;
        let before = self.kernel.now_us().map_err(Error::io)?;
        let device = match method {
            ClockMethod::Ctrl1 => self.clock_ctrl1(deadline)?,
            ClockMethod::Legacy => self.clock_legacy(deadline)?,
        };
        let after = self.kernel.now_us().map_err(Error::io)?;
        Ok(time_sync::Sample {
            before,
            after,
            device,
        })
    }
    pub fn next_unused_channel(&self) -> Result<u32> {
        self.fd()?;
        Ok(self.startup.next_unused()?)
    }
    pub fn channel(&mut self, channel: u32, opening: bool, deadline: f64) -> Result<()> {
        let fd = self.fd()?;
        self.startup.channel_check(channel, opening)?;
        timeout(&self.kernel, deadline)?;
        self.startup.channel_begin(channel, opening)?;
        let result = (|| {
            if opening && self.profile == Profile::Platform && self.queue.is_none() {
                // Install before submission: a partial prime never frees live URBs.
                self.queue = Some(queue::Queue::new());
                self.queue
                    .as_mut()
                    .unwrap()
                    .start(&mut self.kernel, fd)
                    .map_err(Error::disconnect)?;
            }
            let wait = timeout(&self.kernel, deadline)?;
            if self.control(
                usb::setup(if opening { 3 } else { 4 }, channel)?,
                &mut [],
                wait,
            )? != 0
            {
                return Err(Error::io_code(libc::EIO));
            }
            Ok(())
        })();
        if let Err(e) = result {
            if self.queue.is_some() {
                self.close();
            }
            return Err(e);
        }
        self.startup.channel_complete(channel, opening)?;
        if !opening && self.startup.snapshot()[2] == 0 {
            if let Some(q) = &mut self.queue {
                if let Err(e) = q.stop(&mut self.kernel, fd, deadline) {
                    self.close();
                    return Err(e);
                }
            }
            self.queue = None;
        }
        Ok(())
    }
    fn bulk(&mut self, endpoint: u32, data: &mut [u8], deadline: f64) -> Result<usize> {
        let fd = self.fd()?;
        let mut transfer = abi::Bulk {
            endpoint,
            length: data.len() as u32,
            timeout: timeout(&self.kernel, deadline)?,
            data: data.as_mut_ptr().cast(),
        };
        let count = unsafe {
            self.kernel
                .ioctl(fd, abi::BULK, (&mut transfer as *mut abi::Bulk).cast())
        }
        .map_err(Error::io)?;
        if count < 0 {
            return Err(Error::io_code(libc::EIO));
        }
        Ok(count as usize)
    }
    pub fn read(&mut self, deadline: f64, max_bytes: Option<usize>) -> Result<Option<Vec<u8>>> {
        let fd = self.fd()?;
        let limit = max_bytes.unwrap_or(if self.profile == Profile::Platform {
            queue::BYTES
        } else {
            65536
        });
        if !(1..=1024 * 1024).contains(&limit) {
            return Err(Error::new(Kind::Invalid));
        }
        if self.queue.is_some() {
            return self.read_queue(fd, limit, Some(deadline));
        }
        let mut data = vec![0; limit];
        loop {
            match self.bulk(0x83, &mut data, deadline) {
                Ok(count) => {
                    if count > data.len() {
                        return Err(Error::io_code(libc::EIO));
                    }
                    data.truncate(count);
                    return Ok(Some(data));
                }
                Err(e) if e.kind == Kind::Io && e.errno == libc::EINTR => continue,
                Err(e)
                    if e.kind == Kind::Deadline
                        || (e.kind == Kind::Io
                            && [libc::EAGAIN, libc::ETIMEDOUT].contains(&e.errno)) =>
                {
                    return Ok(None)
                }
                Err(e) => return Err(e.disconnect()),
            }
        }
    }
    /// Consume one already available platform IN transfer without waiting. A
    /// synchronous endpoint has no owned queue and therefore yields no data.
    pub fn try_read_queued(&mut self) -> Result<Option<Vec<u8>>> {
        let fd = self.fd()?;
        if self.queue.is_none() {
            return Ok(None);
        }
        self.read_queue(fd, queue::BYTES, None)
    }

    fn read_queue(
        &mut self,
        fd: i32,
        limit: usize,
        deadline: Option<f64>,
    ) -> Result<Option<Vec<u8>>> {
        let queue = self.queue.as_mut().expect("active platform queue");
        let result = match deadline {
            Some(until) => timeout(&self.kernel, until)
                .and_then(|_| queue.read(&mut self.kernel, fd, limit, deadline)),
            None => queue.read(&mut self.kernel, fd, limit, deadline),
        };
        match result {
            Err(e) if e.kind == Kind::Deadline => Ok(None),
            Err(e) => {
                self.close();
                Err(e.disconnect())
            }
            v => v,
        }
    }

    pub fn write(&mut self, data: &[u8], deadline: f64) -> Result<usize> {
        if !(1..=1024 * 1024).contains(&data.len()) {
            return Err(Error::new(Kind::Invalid));
        }
        let mut copy = data.to_vec();
        let count = self.bulk(0x05, &mut copy, deadline)?;
        if count != data.len() {
            return Err(Error::partial());
        }
        Ok(count)
    }
    pub fn close(&mut self) {
        if let Some(fd) = self.fd.take() {
            if self.claimed {
                let mut interface = 0u32;
                // Release can fail after unplug; close still retires all pending I/O.
                let _ = unsafe {
                    self.kernel
                        .ioctl(fd, abi::RELEASE, (&mut interface as *mut u32).cast())
                };
            }
            self.claimed = false;
            let _ = self.kernel.close(fd);
        }
        self.queue = None;
    }
}
impl<K: Kernel> Drop for Device<K> {
    fn drop(&mut self) {
        self.close();
    }
}

#[cfg(test)]
mod tests;
