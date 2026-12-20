use std::{
    ffi::CStr,
    io::{self, Read},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
};
pub const fn ioctl(direction: u64, number: u64, size: usize) -> u64 {
    direction << 30 | (size as u64) << 16 | ('H' as u64) << 8 | number
}
pub const DESCRIPTOR_SIZE: u64 = ioctl(2, 1, 4);
pub const DESCRIPTOR: u64 = ioctl(2, 2, 4100);
pub const INFO: u64 = ioctl(2, 3, 8);
pub const FEATURE: u64 = ioctl(3, 6, 64);
pub const GET_FEATURE: u64 = ioctl(3, 7, 64);
pub const SERIAL: u64 = ioctl(2, 8, 256);
/// Injectable OS operations. Buffers are borrowed synchronously, never retained.
pub trait Kernel: Send {
    fn open(&mut self, path: &CStr, writable: bool) -> io::Result<i32>;
    fn device_number(&mut self, fd: i32) -> io::Result<(bool, u32, u32)>;
    fn ioctl(&mut self, fd: i32, command: u64, buffer: &mut [u8]) -> io::Result<usize>;
    fn wait(&mut self, fd: i32, timeout: f64) -> io::Result<bool>;
    fn read(&mut self, fd: i32, buffer: &mut [u8]) -> io::Result<usize>;
    fn now(&self) -> io::Result<f64>;
    fn resolve(&mut self, path: &Path) -> io::Result<PathBuf>;
    fn text(&mut self, path: &Path) -> io::Result<String>;
    fn close(&mut self, fd: i32) -> io::Result<()>;
}
#[derive(Default)]
pub struct System;
fn checked(v: i32) -> io::Result<i32> {
    if v < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(v)
    }
}
impl Kernel for System {
    fn open(&mut self, path: &CStr, writable: bool) -> io::Result<i32> {
        checked(unsafe {
            libc::open(
                path.as_ptr(),
                (if writable {
                    libc::O_RDWR
                } else {
                    libc::O_RDONLY
                }) | libc::O_NONBLOCK
                    | libc::O_CLOEXEC
                    | libc::O_NOFOLLOW,
            )
        })
    }
    fn device_number(&mut self, fd: i32) -> io::Result<(bool, u32, u32)> {
        let mut s = std::mem::MaybeUninit::<libc::stat>::uninit();
        checked(unsafe { libc::fstat(fd, s.as_mut_ptr()) })?;
        let s = unsafe { s.assume_init() };
        Ok((
            s.st_mode & libc::S_IFMT == libc::S_IFCHR,
            libc::major(s.st_rdev),
            libc::minor(s.st_rdev),
        ))
    }
    fn ioctl(&mut self, fd: i32, command: u64, buffer: &mut [u8]) -> io::Result<usize> {
        let size = match command {
            DESCRIPTOR_SIZE => 4,
            DESCRIPTOR => 4100,
            INFO => 8,
            FEATURE | GET_FEATURE => 64,
            SERIAL => 256,
            _ => return Err(io::Error::from_raw_os_error(libc::EINVAL)),
        };
        if buffer.len() != size {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        // These ioctls copy bounded bytes; no userspace alignment or nested pointer.
        checked(unsafe { libc::ioctl(fd, command as libc::c_ulong, buffer.as_mut_ptr()) })
            .map(|v| v as usize)
    }
    fn wait(&mut self, fd: i32, timeout: f64) -> io::Result<bool> {
        if !timeout.is_finite() || timeout <= 0.0 {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        // ppoll supports sub-millisecond deadlines and descriptors above FD_SETSIZE.
        let timeout = timeout.min(60000.0);
        let stamp = libc::timespec {
            tv_sec: timeout.floor() as libc::time_t,
            tv_nsec: ((timeout - timeout.floor()) * 1e9).floor() as libc::c_long,
        };
        let mut p = libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        };
        let n = checked(unsafe { libc::ppoll(&mut p, 1, &stamp, std::ptr::null()) })?;
        if p.revents & libc::POLLNVAL != 0 {
            return Err(io::Error::from_raw_os_error(libc::EBADF));
        }
        // Like select(), let read() report EOF/device errors on HUP/ERR.
        Ok(n > 0 && p.revents & (libc::POLLIN | libc::POLLHUP | libc::POLLERR) != 0)
    }
    fn read(&mut self, fd: i32, buffer: &mut [u8]) -> io::Result<usize> {
        let n = unsafe { libc::read(fd, buffer.as_mut_ptr().cast(), buffer.len()) };
        if n < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(n as usize)
        }
    }
    fn now(&self) -> io::Result<f64> {
        let mut s = std::mem::MaybeUninit::<libc::timespec>::uninit();
        checked(unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, s.as_mut_ptr()) })?;
        let s = unsafe { s.assume_init() };
        Ok(s.tv_sec as f64 + s.tv_nsec as f64 / 1e9)
    }
    fn resolve(&mut self, path: &Path) -> io::Result<PathBuf> {
        path.canonicalize()
    }
    fn text(&mut self, path: &Path) -> io::Result<String> {
        let mut out = String::new();
        let file = std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NONBLOCK | libc::O_NOCTTY)
            .open(path)?;
        if !file.metadata()?.is_file() {
            return Err(io::ErrorKind::InvalidData.into());
        }
        file.take(129).read_to_string(&mut out)?;
        if out.len() > 128 {
            return Err(io::Error::from_raw_os_error(libc::EOVERFLOW));
        }
        Ok(out)
    }
    fn close(&mut self, fd: i32) -> io::Result<()> {
        checked(unsafe { libc::close(fd) }).map(|_| ())
    }
}
