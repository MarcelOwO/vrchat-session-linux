//! Linux boundary. Only the enumerated single-plane capture ioctls are allowed.
use std::{
    ffi::CStr,
    io,
    path::{Path, PathBuf},
    ptr::NonNull,
};
pub const QUERYCAP: u64 = 0x80685600;
pub const S_FMT: u64 = 0xc0d05605;
pub const TRY_FMT: u64 = 0xc0d05640;
pub const REQBUFS: u64 = 0xc0145608;
pub const QUERYBUF: u64 = 0xc0585609;
pub const QBUF: u64 = 0xc058560f;
pub const DQBUF: u64 = 0xc0585611;
pub const STREAMON: u64 = 0x40045612;
pub const STREAMOFF: u64 = 0x40045613;
pub const G_PARM: u64 = 0xc0cc5615;
pub const UVC_QUERY: u64 = 0xc0107521;
#[repr(C)]
pub struct XuQuery {
    pub unit: u8,
    pub selector: u8,
    pub query: u8,
    pub size: u16,
    pub data: *mut u8,
}
pub trait Mapping: Send {
    fn length(&self) -> usize;
    fn copy(&self, offset: usize, output: &mut [u8]) -> io::Result<()>;
    fn unmap(&mut self) -> io::Result<()>;
}
pub trait Kernel: Send {
    type Map: Mapping;
    fn open(&mut self, path: &CStr) -> io::Result<i32>;
    fn open_readonly(&mut self, _path: &CStr) -> io::Result<i32> {
        Err(io::Error::from_raw_os_error(libc::ENOTSUP))
    }
    fn device_number(&mut self, fd: i32) -> io::Result<(bool, u32, u32)>;
    fn ioctl(&mut self, fd: i32, command: u64, data: &mut [u8]) -> io::Result<()>;
    fn map(&mut self, fd: i32, length: usize, offset: u32) -> io::Result<Self::Map>;
    fn poll(&mut self, fd: i32, timeout_ms: i32) -> io::Result<i16>;
    fn now_ns(&self) -> io::Result<u64>;
    fn resolve(&mut self, path: &Path) -> io::Result<PathBuf>;
    fn bytes(&mut self, path: &Path) -> io::Result<Vec<u8>>;
    fn usb_descriptors(&mut self, path: &Path) -> io::Result<Vec<u8>> {
        self.bytes(path)
    }
    fn uvc(&mut self, _fd: i32, _unit: u8, _query: u8, _data: &mut [u8]) -> io::Result<()> {
        Err(io::Error::from_raw_os_error(libc::ENOTSUP))
    }
    fn delay_ms(&mut self) -> io::Result<()> {
        std::thread::sleep(std::time::Duration::from_millis(1));
        Ok(())
    }
    fn close(&mut self, fd: i32) -> io::Result<()>;
}
pub struct System;
pub struct Memory {
    pointer: Option<NonNull<u8>>,
    length: usize,
}
// Ownership is moved between callers only under the device mutex. No slice to
// kernel-owned memory escapes; copying occurs only while its buffer is dequeued.
unsafe impl Send for Memory {}
impl Mapping for Memory {
    fn length(&self) -> usize {
        self.length
    }
    fn copy(&self, offset: usize, output: &mut [u8]) -> io::Result<()> {
        if offset
            .checked_add(output.len())
            .is_none_or(|end| end > self.length)
        {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        let p = self
            .pointer
            .ok_or_else(|| io::Error::from_raw_os_error(libc::EBADF))?;
        unsafe {
            std::ptr::copy_nonoverlapping(
                p.as_ptr().add(offset),
                output.as_mut_ptr(),
                output.len(),
            );
        }
        Ok(())
    }
    fn unmap(&mut self) -> io::Result<()> {
        if let Some(p) = self.pointer.take() {
            if unsafe { libc::munmap(p.as_ptr().cast(), self.length) } < 0 {
                return Err(io::Error::last_os_error());
            }
        }
        Ok(())
    }
}
impl Drop for Memory {
    fn drop(&mut self) {
        let _ = self.unmap();
    }
}
impl Kernel for System {
    type Map = Memory;
    fn open_readonly(&mut self, path: &CStr) -> io::Result<i32> {
        let fd = unsafe {
            libc::open(
                path.as_ptr(),
                libc::O_RDONLY | libc::O_NONBLOCK | libc::O_CLOEXEC | libc::O_NOFOLLOW,
            )
        };
        if fd < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(fd)
        }
    }
    fn usb_descriptors(&mut self, path: &Path) -> io::Result<Vec<u8>> {
        use std::io::Read;
        let mut data = Vec::new();
        std::fs::File::open(path)?
            .take(1024 * 1024 + 1)
            .read_to_end(&mut data)?;
        if data.len() > 1024 * 1024 {
            return Err(io::Error::from_raw_os_error(libc::EOVERFLOW));
        }
        Ok(data)
    }
    fn uvc(&mut self, fd: i32, unit: u8, query: u8, data: &mut [u8]) -> io::Result<()> {
        let valid = match query {
            0x85 => data.len() == 2,
            0x86 => data.len() == 1,
            0x81 | 0x01 => (18..=65535).contains(&data.len()),
            _ => false,
        };
        if unit == 0 || !valid {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        let mut q = XuQuery {
            unit,
            selector: 2,
            query,
            size: data.len() as u16,
            data: data.as_mut_ptr(),
        };
        if unsafe { libc::ioctl(fd, UVC_QUERY as libc::c_ulong, &mut q) } < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    }
    fn open(&mut self, path: &CStr) -> io::Result<i32> {
        let fd = unsafe {
            libc::open(
                path.as_ptr(),
                libc::O_RDWR | libc::O_NONBLOCK | libc::O_CLOEXEC | libc::O_NOFOLLOW,
            )
        };
        if fd < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(fd)
        }
    }
    fn device_number(&mut self, fd: i32) -> io::Result<(bool, u32, u32)> {
        let mut s = std::mem::MaybeUninit::<libc::stat>::uninit();
        if unsafe { libc::fstat(fd, s.as_mut_ptr()) } < 0 {
            return Err(io::Error::last_os_error());
        }
        let s = unsafe { s.assume_init() };
        Ok((
            s.st_mode & libc::S_IFMT == libc::S_IFCHR,
            libc::major(s.st_rdev),
            libc::minor(s.st_rdev),
        ))
    }
    fn ioctl(&mut self, fd: i32, command: u64, data: &mut [u8]) -> io::Result<()> {
        let length = match command {
            QUERYCAP => 104,
            S_FMT | TRY_FMT => 208,
            REQBUFS => 20,
            QUERYBUF | QBUF | DQBUF => 88,
            STREAMON | STREAMOFF => 4,
            G_PARM => 204,
            _ => 0,
        };
        if length == 0 || data.len() != length {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        if unsafe { libc::ioctl(fd, command as libc::c_ulong, data.as_mut_ptr()) } < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    }
    fn map(&mut self, fd: i32, length: usize, offset: u32) -> io::Result<Memory> {
        if !(320000..=16 * 1024 * 1024).contains(&length) {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        let p = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                length,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                fd,
                offset as libc::off_t,
            )
        };
        if p == libc::MAP_FAILED {
            return Err(io::Error::last_os_error());
        }
        let Some(pointer) = NonNull::new(p.cast()) else {
            unsafe {
                libc::munmap(p, length);
            };
            return Err(io::Error::from_raw_os_error(libc::ENOMEM));
        };
        Ok(Memory {
            pointer: Some(pointer),
            length,
        })
    }
    fn poll(&mut self, fd: i32, timeout_ms: i32) -> io::Result<i16> {
        if timeout_ms < 0 {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        let mut p = libc::pollfd {
            fd,
            events: libc::POLLIN | libc::POLLPRI | libc::POLLERR | libc::POLLHUP,
            revents: 0,
        };
        if unsafe { libc::poll(&mut p, 1, timeout_ms) } < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(p.revents)
        }
    }
    fn now_ns(&self) -> io::Result<u64> {
        let mut t = libc::timespec {
            tv_sec: 0,
            tv_nsec: 0,
        };
        if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut t) } < 0 {
            return Err(io::Error::last_os_error());
        }
        let n = (t.tv_sec as i128) * 1_000_000_000 + t.tv_nsec as i128;
        u64::try_from(n).map_err(|_| io::Error::from_raw_os_error(libc::EOVERFLOW))
    }
    fn resolve(&mut self, path: &Path) -> io::Result<PathBuf> {
        std::fs::canonicalize(path)
    }
    fn bytes(&mut self, path: &Path) -> io::Result<Vec<u8>> {
        use std::io::Read;
        let mut data = Vec::new();
        std::fs::File::open(path)?
            .take(4097)
            .read_to_end(&mut data)?;
        if data.len() > 4096 {
            return Err(io::Error::from_raw_os_error(libc::EOVERFLOW));
        }
        Ok(data)
    }
    fn close(&mut self, fd: i32) -> io::Result<()> {
        if unsafe { libc::close(fd) } < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    }
}
