//! Bounded local control exchanges with the same-user producer.
use super::same_user;
use std::{
    fs,
    io::{self, Read, Write},
    os::{
        fd::{AsRawFd, FromRawFd},
        unix::{
            fs::{FileTypeExt, MetadataExt},
            net::UnixStream,
        },
    },
    path::Path,
    time::{Duration, Instant},
};

fn remaining(deadline: Instant) -> io::Result<Duration> {
    deadline
        .checked_duration_since(Instant::now())
        .filter(|t| !t.is_zero())
        .ok_or_else(|| io::ErrorKind::TimedOut.into())
}

pub(crate) fn connect(root: &Path, name: &str, deadline: Instant) -> io::Result<UnixStream> {
    let uid = unsafe { libc::getuid() };
    let dir = fs::symlink_metadata(root)?;
    let path = root.join(name);
    let node = fs::symlink_metadata(&path)?;
    if !dir.is_dir()
        || dir.uid() != uid
        || dir.mode() & 0o022 != 0
        || !node.file_type().is_socket()
        || node.uid() != uid
        || node.mode() & 0o022 != 0
    {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    // UnixStream::connect has no timeout; a full Unix listener backlog can
    // block connect itself. Install SO_SNDTIMEO before the first syscall.
    let mut addr: libc::sockaddr_un = unsafe { std::mem::zeroed() };
    addr.sun_family = libc::AF_UNIX as _;
    let bytes = path.as_os_str().as_encoded_bytes();
    if bytes.len() >= addr.sun_path.len() || bytes.contains(&0) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    for (to, from) in addr.sun_path.iter_mut().zip(bytes) {
        *to = *from as _;
    }
    let fd = unsafe { libc::socket(libc::AF_UNIX, libc::SOCK_STREAM | libc::SOCK_CLOEXEC, 0) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // The stream uniquely owns fd on all success and failure paths below.
    let socket = unsafe { UnixStream::from_raw_fd(fd) };
    socket.set_write_timeout(Some(remaining(deadline)?))?;
    if unsafe {
        libc::connect(
            socket.as_raw_fd(),
            (&raw const addr).cast(),
            size_of_val(&addr) as _,
        )
    } != 0
    {
        return Err(io::Error::last_os_error());
    }
    same_user(&socket)?;
    Ok(socket)
}

pub(crate) fn transfer<const N: usize>(
    mut socket: UnixStream,
    bytes: &[u8],
    deadline: Instant,
) -> io::Result<[u8; N]> {
    let mut to_send = bytes;
    while !to_send.is_empty() {
        socket.set_write_timeout(Some(remaining(deadline)?))?;
        match socket.write(to_send) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(n) => to_send = &to_send[n..],
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    let mut reply = [0; N];
    let mut n = 0;
    while n < reply.len() {
        socket.set_read_timeout(Some(remaining(deadline)?))?;
        match socket.read(&mut reply[n..]) {
            Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
            Ok(k) => n += k,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(reply)
}
