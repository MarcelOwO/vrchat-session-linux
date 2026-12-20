//! Native, bounded single-plane V4L2 capture. No implicit sensor configuration.
#[cfg(not(all(target_os = "linux", target_arch = "x86_64")))]
compile_error!("sranipal-v4l2 requires Linux x86-64");
pub mod discovery;
pub mod sensor;
pub mod sys;
use std::{
    ffi::CString,
    io,
    path::{Path, PathBuf},
};
use sys::{Kernel, Mapping};
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(i32)]
pub enum Kind {
    Invalid = 10,
    State = 11,
    Io = 12,
    Frame = 13,
    Identity = 14,
    Sensor = 15,
    UvcIo = 16,
    Packing = 17,
    Timeout = 20,
    NotFound = 21,
    Ambiguous = 22,
    Unconfirmed = 23,
    Reconnect = 24,
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Error {
    pub kind: Kind,
    pub errno: i32,
}
pub type Result<T> = std::result::Result<T, Error>;
fn error(kind: Kind) -> Error {
    Error { kind, errno: 0 }
}
impl From<io::Error> for Error {
    fn from(e: io::Error) -> Self {
        Self {
            kind: Kind::Io,
            errno: e.raw_os_error().unwrap_or(libc::EIO),
        }
    }
}
fn u32_at(b: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(b[offset..offset + 4].try_into().unwrap())
}
fn i64_at(b: &[u8], offset: usize) -> i64 {
    i64::from_le_bytes(b[offset..offset + 8].try_into().unwrap())
}
fn put(b: &mut [u8], offset: usize, value: u32) {
    b[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
}
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Candidate {
    pub node: String,
    pub interface: PathBuf,
    pub usb_id: Option<String>,
    pub name: String,
    pub index: Option<u32>,
    pub serial: Option<Vec<u8>>,
    pub sysfs: PathBuf,
}
impl Candidate {
    fn validate(&self) -> Result<()> {
        let suffix = self.node.strip_prefix("/dev/video").unwrap_or("");
        if suffix.is_empty()
            || suffix.len() > 32
            || !suffix.bytes().all(|c| c.is_ascii_digit())
            || !self.interface.is_absolute()
            || !self.sysfs.is_absolute()
            || self.interface.as_os_str().len() > 4096
            || self.sysfs.as_os_str().len() > 4096
            || self.name.len() > 256
            || self.name.contains('\0')
            || self.interface.as_os_str().as_encoded_bytes().contains(&0)
            || self.sysfs.as_os_str().as_encoded_bytes().contains(&0)
            || self.serial.as_ref().is_some_and(|s| s.len() > 4096)
        {
            return Err(error(Kind::Invalid));
        }
        if let Some(id) = &self.usb_id {
            if id.len() != 9
                || id.as_bytes()[4] != b':'
                || !id
                    .bytes()
                    .enumerate()
                    .all(|(i, b)| i == 4 || b.is_ascii_hexdigit())
            {
                return Err(error(Kind::Invalid));
            }
        }
        Ok(())
    }
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum State {
    Open = 0,
    Prepared = 1,
    Streaming = 2,
    Stopped = 3,
    Failed = 4,
    Closed = 5,
}
#[derive(Clone, Debug, Default)]
pub struct Stats {
    pub sequence: u32,
    pub last: Option<u32>,
    pub damaged: u64,
    pub short: u64,
    pub missing: u64,
    pub superseded: u64,
    pub discontinuities: u64,
    pub age_ms: Option<f64>,
}
#[derive(Debug)]
pub struct Frame {
    pub sequence: u32,
    pub device_sequence: u32,
    pub host_ns: u64,
    pub device_ns: Option<u64>,
    pub source: u32,
    pub pixels: Vec<u8>,
}
pub struct Device<K: Kernel> {
    kernel: K,
    fd: Option<i32>,
    maps: Vec<K::Map>,
    pub state: State,
    pub stride: usize,
    required: usize,
    queued: bool,
    stop_failure: Option<Error>,
    pub stats: Stats,
    identity: Candidate,
    sensor: Option<sensor::Binding>,
    pub sensor_status: sensor::Diagnostics,
}
impl<K: Kernel> Device<K> {
    fn open_identity(mut kernel: K, candidate: &Candidate, readonly: bool) -> Result<Self> {
        candidate.validate()?;
        let path = CString::new(candidate.node.as_str()).map_err(|_| error(Kind::Invalid))?;
        let fd = if readonly {
            kernel.open_readonly(&path)?
        } else {
            kernel.open(&path)?
        };
        let mut d = Self {
            kernel,
            fd: Some(fd),
            maps: Vec::new(),
            state: State::Open,
            stride: 0,
            required: 0,
            queued: false,
            stop_failure: None,
            stats: Stats::default(),
            identity: candidate.clone(),
            sensor: None,
            sensor_status: sensor::Diagnostics::default(),
        };
        d.verify(candidate)?;
        Ok(d)
    }
    pub fn open(kernel: K, candidate: &Candidate) -> Result<Self> {
        let mut d = Self::open_identity(kernel, candidate, false)?;
        let mut cap = [0; 104];
        d.call(sys::QUERYCAP, &mut cap)?;
        let flags = if u32_at(&cap, 84) & 0x80000000 != 0 {
            u32_at(&cap, 88)
        } else {
            u32_at(&cap, 84)
        };
        if flags & 0x04000001 != 0x04000001 {
            return Err(error(Kind::Frame));
        }
        Ok(d)
    }
    /// Identity-bound read-only capability/TRY_FMT probe. No configuration,
    /// mappings, queues, sensor controls or streaming. None=TRY_FMT unavailable.
    pub fn probe(kernel: K, candidate: &Candidate) -> Result<Option<bool>> {
        let mut d = Self::open_identity(kernel, candidate, true)?;
        let result = (|| {
            let mut cap = [0; 104];
            d.call(sys::QUERYCAP, &mut cap)?;
            let flags = if u32_at(&cap, 84) & 0x80000000 != 0 {
                u32_at(&cap, 88)
            } else {
                u32_at(&cap, 84)
            };
            if flags & 0x04000001 != 0x04000001 {
                return Ok(Some(false));
            }
            let mut fmt = [0; 208];
            put(&mut fmt, 0, 1);
            put(&mut fmt, 8, 400);
            put(&mut fmt, 12, 400);
            put(&mut fmt, 16, u32::from_le_bytes(*b"YUYV"));
            put(&mut fmt, 20, 1);
            match d.call(sys::TRY_FMT, &mut fmt) {
                Err(e) if e.errno == libc::ENOTTY => Ok(None),
                Err(e) if e.errno == libc::EINVAL => Ok(Some(false)),
                Err(e) => Err(e),
                Ok(()) => Ok(Some(
                    [
                        u32_at(&fmt, 8),
                        u32_at(&fmt, 12),
                        u32_at(&fmt, 16),
                        u32_at(&fmt, 20),
                    ] == [400, 400, u32::from_le_bytes(*b"YUYV"), 1],
                )),
            }
        })();
        // Like Python's finally-close, report close failure even after a probe
        // result/error. The fd has been retired and is never retried.
        d.close()?;
        result
    }
    fn text(&mut self, path: &Path) -> Result<String> {
        String::from_utf8(self.kernel.bytes(path)?)
            .map(|s| s.trim().to_string())
            .map_err(|_| error(Kind::Identity))
    }
    fn verify(&mut self, c: &Candidate) -> Result<Option<PathBuf>> {
        let (character, major, minor) = self.kernel.device_number(self.borrow_fd()?)?;
        if !character {
            return Err(error(Kind::Identity));
        }
        let entry = c.sysfs.join("dev/char").join(format!("{major}:{minor}"));
        let interface = self.kernel.resolve(&entry.join("device"))?;
        if interface != c.interface {
            return Err(error(Kind::Identity));
        }
        if let Some(index) = c.index {
            if self.text(&entry.join("index"))?.parse::<u32>().ok() != Some(index) {
                return Err(error(Kind::Identity));
            }
        }
        if c.usb_id.is_none() && self.text(&entry.join("name"))? != c.name {
            return Err(error(Kind::Identity));
        }
        for parent in interface.ancestors() {
            let vendor = match self.text(&parent.join("idVendor")) {
                Ok(v) => v,
                Err(e) if e.errno == libc::ENOENT => continue,
                Err(e) => return Err(e),
            };
            let product = match self.text(&parent.join("idProduct")) {
                Ok(v) => v,
                Err(e) if e.errno == libc::ENOENT => continue,
                Err(e) => return Err(e),
            };
            if c.usb_id.as_deref()
                != Some(format!("{}:{}", vendor.to_lowercase(), product.to_lowercase()).as_str())
            {
                return Err(error(Kind::Identity));
            }
            if let Some(serial) = &c.serial {
                let mut found = self.kernel.bytes(&parent.join("serial"))?;
                while found.last() == Some(&b'\n') {
                    found.pop();
                }
                if &found != serial {
                    return Err(error(Kind::Identity));
                }
            }
            return Ok(Some(parent.to_path_buf()));
        }
        if c.usb_id.is_some() {
            return Err(error(Kind::Identity));
        }
        Ok(None)
    }
    /// Borrow only while the caller exclusively owns the device lock. The fd
    /// must not be closed, reconfigured or used for capture by the borrower.
    pub fn borrow_fd(&self) -> Result<i32> {
        self.fd.ok_or_else(|| error(Kind::State))
    }
    pub fn buffers(&self) -> usize {
        self.maps.len()
    }
    pub fn streaming(&self) -> bool {
        self.state == State::Streaming
    }
    fn call(&mut self, command: u64, data: &mut [u8]) -> Result<()> {
        let fd = self.borrow_fd()?;
        self.kernel.ioctl(fd, command, data).map_err(Into::into)
    }
    fn buffer(index: u32) -> [u8; 88] {
        let mut b = [0; 88];
        put(&mut b, 0, index);
        put(&mut b, 4, 1);
        put(&mut b, 60, 1);
        b
    }
    pub fn prepare(&mut self) -> Result<()> {
        if self.state != State::Open {
            return Err(error(Kind::State));
        }
        let result = self.prepare_inner();
        if result.is_err() {
            self.state = State::Failed;
        }
        result
    }
    fn prepare_inner(&mut self) -> Result<()> {
        let mut fmt = [0; 208];
        put(&mut fmt, 0, 1);
        put(&mut fmt, 8, 400);
        put(&mut fmt, 12, 400);
        put(&mut fmt, 16, u32::from_le_bytes(*b"YUYV"));
        put(&mut fmt, 20, 1);
        self.call(sys::S_FMT, &mut fmt)?;
        if [
            u32_at(&fmt, 8),
            u32_at(&fmt, 12),
            u32_at(&fmt, 16),
            u32_at(&fmt, 20),
        ] != [400, 400, u32::from_le_bytes(*b"YUYV"), 1]
        {
            return Err(error(Kind::Frame));
        }
        self.stride = u32_at(&fmt, 24) as usize;
        if !(800..=65536).contains(&self.stride) {
            return Err(error(Kind::Frame));
        }
        self.required = self.stride * 399 + 800;
        if !(self.required..=16 * 1024 * 1024).contains(&(u32_at(&fmt, 28) as usize)) {
            return Err(error(Kind::Frame));
        }
        let mut req = [0; 20];
        put(&mut req, 0, 4);
        put(&mut req, 4, 1);
        put(&mut req, 8, 1);
        self.call(sys::REQBUFS, &mut req)?;
        let count = u32_at(&req, 0);
        if !(2..=32).contains(&count) {
            return Err(error(Kind::Frame));
        }
        for index in 0..count {
            let mut b = Self::buffer(index);
            self.call(sys::QUERYBUF, &mut b)?;
            let length = u32_at(&b, 72) as usize;
            if !(self.required..=16 * 1024 * 1024).contains(&length) {
                return Err(error(Kind::Frame));
            }
            let fd = self.borrow_fd()?;
            let mapping = self.kernel.map(fd, length, u32_at(&b, 64))?;
            if mapping.length() != length {
                return Err(error(Kind::Frame));
            }
            self.maps.push(mapping);
            self.queued = true;
            self.call(sys::QBUF, &mut b)?;
        }
        self.state = State::Prepared;
        Ok(())
    }
    pub fn start(&mut self) -> Result<()> {
        if self.state != State::Prepared {
            return Err(error(Kind::State));
        }
        self.queued = true;
        match self.call(sys::STREAMON, &mut 1u32.to_le_bytes()) {
            Ok(()) => {
                self.state = State::Streaming;
                Ok(())
            }
            Err(e) => {
                self.state = State::Failed;
                Err(e)
            }
        }
    }
    pub fn stop(&mut self) -> Result<()> {
        if !self.queued {
            return self.stop_failure.map_or(Ok(()), Err);
        }
        self.queued = false;
        let result = self.call(sys::STREAMOFF, &mut 1u32.to_le_bytes());
        if let Err(e) = result {
            self.stop_failure = Some(e);
            self.state = State::Failed;
        } else if self.state != State::Failed {
            self.state = State::Stopped;
        }
        result
    }
    pub fn release_buffers(&mut self) -> Result<()> {
        // The Python sensor-release sequence still borrows this fd. A failed
        // stop must retain both fd and mappings until final close; otherwise
        // a later sensor ioctl could use an fd reused by another thread.
        self.stop()?;
        let result = self.unmap_all();
        if self.state == State::Prepared {
            self.state = State::Stopped;
        }
        result
    }
    fn unmap_all(&mut self) -> Result<()> {
        let mut first = None;
        for mut mapping in self.maps.drain(..).rev() {
            if let Err(e) = mapping.unmap() {
                first.get_or_insert(e.into());
            }
        }
        first.map_or(Ok(()), Err)
    }
    pub fn close(&mut self) -> Result<()> {
        let mut first = self.controls_before_stop().err();
        if let Err(e) = self.stop() {
            first.get_or_insert(e);
        }
        if let Err(e) = self.controls_before_unmap() {
            first.get_or_insert(e);
        }
        if self.stop_failure.is_none() {
            if let Err(e) = self.unmap_all() {
                first.get_or_insert(e);
            }
        }
        if let Err(e) = self.controls_after_unmap() {
            first.get_or_insert(e);
        }
        // Final close is after all borrowed sensor operations. If STREAMOFF
        // failed, retire the fd before releasing possibly active mappings.
        if self.stop_failure.is_some() {
            if let Some(fd) = self.fd.take() {
                if let Err(e) = self.kernel.close(fd) {
                    first.get_or_insert(e.into());
                }
            }
        }
        if let Err(e) = self.unmap_all() {
            first.get_or_insert(e);
        }
        if let Some(fd) = self.fd.take() {
            if let Err(e) = self.kernel.close(fd) {
                first.get_or_insert(e.into());
            }
        }
        self.state = State::Closed;
        self.stop_failure = None;
        first.map_or(Ok(()), Err)
    }
    pub fn fps(&mut self) -> Option<f64> {
        let mut p = [0; 204];
        put(&mut p, 0, 1);
        self.call(sys::G_PARM, &mut p).ok()?;
        let (n, d) = (u32_at(&p, 12), u32_at(&p, 16));
        if n == 0 || d == 0 {
            None
        } else {
            Some(d as f64 / n as f64)
        }
    }
    fn ready(&mut self, ms: i32) -> Result<bool> {
        let fd = self.borrow_fd()?;
        let flags = match self.kernel.poll(fd, ms) {
            Ok(f) => f,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => return Ok(false),
            Err(e) => return Err(e.into()),
        };
        if flags & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL) != 0 {
            return Err(error(Kind::Frame));
        }
        Ok(flags & (libc::POLLIN | libc::POLLPRI) != 0)
    }
    fn complete(&mut self, b: &[u8; 88]) -> Result<bool> {
        let seq = u32_at(b, 56);
        if let Some(last) = self.stats.last {
            let delta = seq.wrapping_sub(last);
            if delta > 0 && delta < 0x80000000 {
                self.stats.missing = self.stats.missing.saturating_add((delta - 1) as u64);
            } else {
                self.stats.discontinuities = self.stats.discontinuities.saturating_add(1);
            }
        }
        self.stats.last = Some(seq);
        if u32_at(b, 12) & 0x40 != 0 {
            self.stats.damaged = self.stats.damaged.saturating_add(1);
            return Ok(false);
        }
        if u32_at(b, 16) != 1 {
            return Err(error(Kind::Frame));
        }
        let used = u32_at(b, 8) as usize;
        if used < self.required {
            self.stats.short = self.stats.short.saturating_add(1);
            return Ok(false);
        }
        if used > self.maps[u32_at(b, 0) as usize].length() {
            return Err(error(Kind::Frame));
        }
        if u32_at(b, 12) & 0xe000 == 0x2000
            && (i64_at(b, 24) < 0 || !(0..1_000_000).contains(&i64_at(b, 32)))
        {
            return Err(error(Kind::Frame));
        }
        Ok(true)
    }
    fn latest(&mut self) -> Result<Option<Frame>> {
        let mut owned = Vec::new();
        let mut seen = 0u32;
        let result = (|| {
            let mut latest = None;
            for index in 0..self.maps.len() {
                if index > 0 && !self.ready(0)? {
                    break;
                }
                let mut b = Self::buffer(0);
                if let Err(e) = self.call(sys::DQBUF, &mut b) {
                    if e.kind == Kind::Io && [libc::EAGAIN, libc::EINTR].contains(&e.errno) {
                        break;
                    }
                    return Err(e);
                }
                let n = u32_at(&b, 0) as usize;
                if n >= self.maps.len() || seen & (1u32 << n) != 0 {
                    return Err(error(Kind::Frame));
                }
                seen |= 1u32 << n;
                owned.push(b);
                if self.complete(&b)? {
                    if latest.is_some() {
                        self.stats.superseded = self.stats.superseded.saturating_add(1);
                    }
                    latest = Some(b);
                }
            }
            let Some(b) = latest else {
                return Ok(None);
            };
            let mapping = &self.maps[u32_at(&b, 0) as usize];
            let mut pixels = vec![0; 320000];
            if self.stride == 800 {
                mapping.copy(0, &mut pixels)?;
            } else {
                for row in 0..400 {
                    mapping.copy(row * self.stride, &mut pixels[row * 800..(row + 1) * 800])?;
                }
            }
            let device_ns = if u32_at(&b, 12) & 0xe000 == 0x2000 {
                Some(
                    u64::try_from(
                        (i64_at(&b, 24) as i128) * 1_000_000_000 + (i64_at(&b, 32) as i128) * 1000,
                    )
                    .map_err(|_| error(Kind::Frame))?,
                )
            } else {
                None
            };
            let source = match u32_at(&b, 12) & 0x70000 {
                0 => 1,
                0x10000 => 2,
                _ => 0,
            };
            Ok(Some(Frame {
                sequence: self.stats.sequence,
                device_sequence: u32_at(&b, 56),
                host_ns: self.kernel.now_ns()?,
                device_ns,
                source,
                pixels,
            }))
        })();
        let mut failure = None;
        for mut b in owned.into_iter().rev() {
            if let Err(e) = self.call(sys::QBUF, &mut b) {
                failure.get_or_insert(e);
            }
        }
        let frame = result?;
        if let Some(e) = failure {
            return Err(e);
        }
        if let Some(f) = &frame {
            self.stats.sequence = self.stats.sequence.wrapping_add(1);
            self.stats.age_ms = f
                .device_ns
                .filter(|t| *t <= f.host_ns)
                .map(|t| (f.host_ns - t) as f64 / 1e6);
        }
        Ok(frame)
    }
    pub fn read(&mut self, timeout: f64) -> Result<Frame> {
        if !timeout.is_finite() || timeout <= 0.0 || timeout > 86400.0 {
            return Err(error(Kind::Invalid));
        }
        if self.state != State::Streaming {
            return Err(error(Kind::State));
        }
        let result = (|| {
            let deadline = (self.kernel.now_ns()? as f64) / 1e9 + timeout;
            loop {
                let remaining = deadline - (self.kernel.now_ns()? as f64) / 1e9;
                if remaining <= 0.0 {
                    return Err(error(Kind::Timeout));
                }
                if self.ready((remaining.min(2147483.0) * 1000.0).ceil().max(1.0) as i32)? {
                    if let Some(frame) = self.latest()? {
                        return Ok(frame);
                    }
                }
            }
        })();
        if result.as_ref().is_err_and(|e| e.kind != Kind::Timeout) {
            self.state = State::Failed;
        }
        result
    }
}
impl<K: Kernel> Drop for Device<K> {
    fn drop(&mut self) {
        let _ = self.close();
    }
}
#[cfg(test)]
mod tests;
