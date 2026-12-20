//! Explicit Linux HTC hidraw owner. No discovery, background thread or writes on open.
#[cfg(not(all(target_os = "linux", target_arch = "x86_64")))]
compile_error!("sranipal-hid supports Linux x86-64 only");
pub mod sys;
pub mod worker;
use sranipal_core::hid;
use std::{ffi::CString, io, path::Path};
use sys::Kernel;
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(i32)]
pub enum Kind {
    Invalid = 10,
    State = 11,
    Io = 12,
    Disconnected = 17,
    Permission = 19,
    Timeout = 20,
    WorkerPanic = 21,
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
    fn io(e: io::Error) -> Self {
        Self {
            kind: Kind::Io,
            errno: e.raw_os_error().unwrap_or(libc::EIO),
        }
    }
    fn gone(mut self) -> Self {
        if self.kind == Kind::Io
            && [libc::ENODEV, libc::ENXIO, libc::ESHUTDOWN].contains(&self.errno)
        {
            self.kind = Kind::Disconnected;
        }
        self
    }
    fn port(e: io::Error) -> Self {
        if e.kind() == io::ErrorKind::NotFound {
            Self {
                kind: Kind::Disconnected,
                errno: libc::ENODEV,
            }
        } else {
            Self::io(e)
        }
    }
}
impl From<hid::Error> for Error {
    fn from(_: hid::Error) -> Self {
        Self::new(Kind::Invalid)
    }
}
fn port_name(name: &str) -> bool {
    let Some((bus, ports)) = name.split_once('-') else {
        return false;
    };
    let number = |n: &str| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit());
    number(bus) && ports.split('.').all(number)
}
pub struct Device<K: Kernel> {
    kernel: K,
    fd: Option<i32>,
    writable: bool,
}
impl<K: Kernel> Device<K> {
    pub fn open(mut kernel: K, node: &str, writable: bool) -> Result<Self> {
        let tail = node
            .strip_prefix("/dev/hidraw")
            .ok_or_else(|| Error::new(Kind::Invalid))?;
        if tail.is_empty() || tail.len() > 32 || !tail.bytes().all(|b| b.is_ascii_digit()) {
            return Err(Error::new(Kind::Invalid));
        }
        let path = CString::new(node).map_err(|_| Error::new(Kind::Invalid))?;
        let fd = kernel.open(&path, writable).map_err(|e| {
            let mut e = Error::io(e).gone();
            if e.errno == libc::ENOENT {
                e.kind = Kind::Disconnected;
            }
            e
        })?;
        let mut owner = Self {
            kernel,
            fd: Some(fd),
            writable,
        };
        if !owner.kernel.device_number(fd).map_err(Error::io)?.0 {
            return Err(Error::new(Kind::Invalid));
        }
        let mut info = [0; 8];
        owner.input_ioctl(sys::INFO, &mut info)?;
        if info != [3, 0, 0, 0, 0xb4, 0x0b, 9, 3] {
            return Err(Error::new(Kind::Invalid));
        }
        Ok(owner)
    }
    fn fd(&self) -> Result<i32> {
        self.fd.ok_or_else(|| Error::new(Kind::State))
    }
    pub fn is_open(&self) -> bool {
        self.fd.is_some()
    }
    pub fn monotonic(&self) -> Result<f64> {
        self.fd()?;
        let now = self.kernel.now().map_err(Error::io)?;
        if !now.is_finite() {
            return Err(Error::new(Kind::Invalid));
        }
        Ok(now)
    }
    fn input_ioctl(&mut self, command: u64, data: &mut [u8]) -> Result<usize> {
        let fd = self.fd()?;
        self.kernel
            .ioctl(fd, command, data)
            .map_err(|e| Error::io(e).gone())
    }
    pub fn descriptor(&mut self) -> Result<Vec<u8>> {
        let mut size = [0; 4];
        self.input_ioctl(sys::DESCRIPTOR_SIZE, &mut size)?;
        let size = u32::from_le_bytes(size) as usize;
        if !(1..=4096).contains(&size) {
            return Err(Error::new(Kind::Invalid));
        }
        let mut descriptor = vec![0; 4100];
        descriptor[..4].copy_from_slice(&(size as u32).to_le_bytes());
        self.input_ioctl(sys::DESCRIPTOR, &mut descriptor)?;
        Ok(descriptor[4..4 + size].to_vec())
    }
    pub fn require_status_usage(&mut self) -> Result<()> {
        if !hid::top_level_usages(&self.descriptor()?)?.contains(&(0xff00, 1)) {
            return Err(Error::new(Kind::Invalid));
        }
        Ok(())
    }
    pub fn require_tracking_status_report(&mut self) -> Result<()> {
        if !hid::has_tracking_status_report(&self.descriptor()?)? {
            return Err(Error::new(Kind::Invalid));
        }
        Ok(())
    }
    pub fn serial(&mut self) -> Result<Vec<u8>> {
        let mut serial = [0; 256];
        let n = self.input_ioctl(sys::SERIAL, &mut serial)?;
        if !(2..=256).contains(&n)
            || serial[n - 1] != 0
            || !serial[..n - 1].iter().all(|b| (0x21..=0x7e).contains(b))
        {
            return Err(Error::new(Kind::Invalid));
        }
        Ok(serial[..n - 1].to_vec())
    }
    pub fn require_port(&mut self, expected: &str, sysfs: &Path) -> Result<()> {
        if !port_name(expected) || expected.len() > 128 {
            return Err(Error::new(Kind::Invalid));
        }
        let fd = self.fd()?;
        let (_, major, minor) = self.kernel.device_number(fd).map_err(Error::io)?;
        let entry = sysfs
            .join("dev/char")
            .join(format!("{major}:{minor}"))
            .join("device");
        let path = self.kernel.resolve(&entry).map_err(Error::port)?;
        for parent in path.ancestors() {
            if let Some(name) = parent
                .file_name()
                .and_then(|n| n.to_str())
                .filter(|n| port_name(n))
            {
                let vendor = self
                    .kernel
                    .text(&parent.join("idVendor"))
                    .map_err(Error::port)?;
                let product = self
                    .kernel
                    .text(&parent.join("idProduct"))
                    .map_err(Error::port)?;
                if name == expected
                    && vendor.trim().eq_ignore_ascii_case("0bb4")
                    && product.trim().eq_ignore_ascii_case("0309")
                    && hid::is_vive_pro_product(
                        self.kernel
                            .text(&parent.join("product"))
                            .map_err(Error::port)?
                            .as_bytes(),
                    )
                {
                    return Ok(());
                }
                break;
            }
        }
        Err(Error::new(Kind::Invalid))
    }
    pub fn read(&mut self, deadline: f64) -> Result<Option<Vec<u8>>> {
        let fd = self.fd()?;
        if !deadline.is_finite() {
            return Err(Error::new(Kind::Invalid));
        }
        loop {
            let now = self.kernel.now().map_err(Error::io)?;
            if !now.is_finite() {
                return Err(Error::new(Kind::Invalid));
            }
            let remaining = deadline - now;
            if remaining <= 0.0 {
                return Ok(None);
            }
            let result = (|| {
                if !self.kernel.wait(fd, remaining)? {
                    return Ok(None);
                }
                let mut report = vec![0; 4096];
                let n = self.kernel.read(fd, &mut report)?;
                if n == 0 {
                    return Err(io::Error::from_raw_os_error(libc::ENODEV));
                }
                if n > report.len() {
                    return Err(io::Error::from_raw_os_error(libc::EIO));
                }
                report.truncate(n);
                Ok(Some(report))
            })();
            match result {
                Err(e) if [Some(libc::EINTR), Some(libc::EAGAIN)].contains(&e.raw_os_error()) => {
                    continue
                }
                other => return other.map_err(|e| Error::io(e).gone()),
            }
        }
    }
    pub fn eye_info(&mut self) -> Result<[u8; 64]> {
        let mut report = [0; 64];
        report[..3].copy_from_slice(&[4, 0x87, 0x29]);
        if self.input_ioctl(sys::GET_FEATURE, &mut report)? != report.len() {
            return Err(Error::io(io::Error::from_raw_os_error(libc::EIO)));
        }
        Ok(report)
    }

    pub fn send_feature(&mut self, report: &[u8]) -> Result<()> {
        let fd = self.fd()?;
        if !self.writable {
            return Err(Error::new(Kind::Permission));
        }
        if !hid::valid_feature(report) {
            return Err(Error::new(Kind::Invalid));
        }
        let mut copy = report.to_vec();
        // Feature failures have uncertain delivery; never retry or classify as
        // reconnectable input loss. The ioctl deadline is owned by the kernel.
        if self
            .kernel
            .ioctl(fd, sys::FEATURE, &mut copy)
            .map_err(Error::io)?
            != 64
        {
            return Err(Error {
                kind: Kind::Io,
                errno: libc::EIO,
            });
        }
        Ok(())
    }
    pub fn close(&mut self) -> Result<()> {
        if let Some(fd) = self.fd.take() {
            self.kernel.close(fd).map_err(Error::io)?;
        }
        Ok(())
    }
}
impl<K: Kernel> Drop for Device<K> {
    fn drop(&mut self) {
        let _ = self.close();
    }
}

#[cfg(test)]
mod tests;
