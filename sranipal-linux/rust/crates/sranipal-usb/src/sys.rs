use std::{
    ffi::{c_void, CStr},
    io,
};
/// Kernel boundary, injectable only through Rust construction, never an environment flag.
/// # Safety
/// Implementations must obey Linux ioctl buffer sizes and retention rules. Only
/// SUBMIT may retain pointers until REAP or fd close. No other thread may touch
/// retained memory after completion; close must retire all pointers before return,
/// including failure returns, and must not panic. File descriptors are exclusive
/// to this owner, never duplicated or externally closed. ioctl must not unwind
/// after retaining a pointer. No method may unwind while the kernel retains
/// transfers. These requirements also apply to test kernels.
pub unsafe trait Kernel: Send {
    fn open(&mut self, path: &CStr) -> io::Result<i32>;
    fn usb_node(&mut self, fd: i32) -> io::Result<bool>;
    fn descriptor(&mut self, fd: i32) -> io::Result<Vec<u8>>;
    /// # Safety
    /// argument and any nested buffers cover the command's declared lengths.
    /// Submitted URB/buffer allocations must remain stable until reap/close.
    unsafe fn ioctl(&mut self, fd: i32, command: u64, argument: *mut c_void) -> io::Result<i32>;
    fn poll(&mut self, fd: i32, timeout: u32) -> io::Result<i16>;
    fn now(&self) -> io::Result<f64>;
    /// Timestamp in the same monotonic clock domain as the transfer deadline.
    /// Transports implementing clock sampling must provide integer microseconds.
    fn now_us(&self) -> io::Result<u64> {
        Err(io::Error::from_raw_os_error(libc::ENOTSUP))
    }
    fn close(&mut self, fd: i32) -> io::Result<()>;
}
#[derive(Default)]
pub struct System;
fn checked(result: i32) -> io::Result<i32> {
    if result < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(result)
    }
}
fn monotonic() -> io::Result<libc::timespec> {
    let mut stamp = std::mem::MaybeUninit::<libc::timespec>::uninit();
    checked(unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, stamp.as_mut_ptr()) })?;
    Ok(unsafe { stamp.assume_init() })
}
fn microseconds(stamp: libc::timespec) -> io::Result<u64> {
    let us = i128::from(stamp.tv_sec) * 1_000_000 + i128::from(stamp.tv_nsec) / 1000;
    u64::try_from(us).map_err(|_| io::Error::from_raw_os_error(libc::EOVERFLOW))
}
// SAFETY: libc uses the checked Linux ABI. Linux fd release destroys pending URBs.
unsafe impl Kernel for System {
    fn open(&mut self, path: &CStr) -> io::Result<i32> {
        checked(unsafe {
            libc::open(
                path.as_ptr(),
                libc::O_RDWR | libc::O_CLOEXEC | libc::O_NOFOLLOW,
            )
        })
    }
    fn usb_node(&mut self, fd: i32) -> io::Result<bool> {
        let mut stat = std::mem::MaybeUninit::<libc::stat>::uninit();
        checked(unsafe { libc::fstat(fd, stat.as_mut_ptr()) })?;
        let stat = unsafe { stat.assume_init() };
        Ok(stat.st_mode & libc::S_IFMT == libc::S_IFCHR && libc::major(stat.st_rdev) == 189)
    }
    fn descriptor(&mut self, fd: i32) -> io::Result<Vec<u8>> {
        let mut bytes = vec![0; 18];
        let count = unsafe { libc::read(fd, bytes.as_mut_ptr().cast(), 18) };
        if count < 0 {
            return Err(io::Error::last_os_error());
        }
        bytes.truncate(count as usize);
        Ok(bytes)
    }
    unsafe fn ioctl(&mut self, fd: i32, command: u64, argument: *mut c_void) -> io::Result<i32> {
        checked(libc::ioctl(fd, command as libc::c_ulong, argument))
    }
    fn poll(&mut self, fd: i32, timeout: u32) -> io::Result<i16> {
        let mut entry = libc::pollfd {
            fd,
            events: libc::POLLOUT,
            revents: 0,
        };
        let count = checked(unsafe { libc::poll(&mut entry, 1, timeout as i32) })?;
        Ok(if count == 0 { 0 } else { entry.revents })
    }
    fn now(&self) -> io::Result<f64> {
        let stamp = monotonic()?;
        Ok(stamp.tv_sec as f64 + stamp.tv_nsec as f64 / 1e9)
    }
    fn now_us(&self) -> io::Result<u64> {
        microseconds(monotonic()?)
    }
    fn close(&mut self, fd: i32) -> io::Result<()> {
        // Linux closes the fd even for EINTR. Retrying could close a reused fd.
        checked(unsafe { libc::close(fd) }).map(|_| ())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn monotonic_microseconds_truncate_submicroseconds_without_floating_point() {
        let convert = |sec, nsec| {
            microseconds(libc::timespec {
                tv_sec: sec,
                tv_nsec: nsec,
            })
        };
        assert_eq!(convert(1, 999).unwrap(), 1_000_000);
        assert_eq!(convert(1, 1000).unwrap(), 1_000_001);
        assert_eq!(
            convert(10_000_000_000, 1000).unwrap(),
            10_000_000_000_000_001
        );
        assert_eq!(
            convert(i64::MAX, 0).unwrap_err().raw_os_error(),
            Some(libc::EOVERFLOW)
        );
    }
}
