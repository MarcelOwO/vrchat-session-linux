//! Endpoint ownership interoperates with EyeParameterServer._acquire_endpoint.
pub(crate) mod client;
use crate::{Error, Result};
use std::fs::{self, File, OpenOptions, Permissions};
use std::io::{self, Read};
use std::os::fd::AsRawFd;
use std::os::unix::{
    fs::{DirBuilderExt, FileExt, FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt},
    net::{UnixListener, UnixStream},
};
use std::path::{Path, PathBuf};

pub(crate) struct Endpoint {
    path: PathBuf,
    owner: File,
    identity: Option<(u64, u64)>,
}
fn owner_record(meta: &fs::Metadata) -> String {
    let ns = i128::from(meta.ctime()) * 1_000_000_000 + i128::from(meta.ctime_nsec());
    format!("{} {} {ns}\n", meta.dev(), meta.ino())
}
impl Endpoint {
    pub fn bind(root: &Path, name: &'static str) -> Result<(Self, UnixListener)> {
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(root)?;
        let uid = unsafe { libc::getuid() };
        let dir = fs::symlink_metadata(root)?;
        if !dir.is_dir() || dir.uid() != uid || dir.mode() & 0o022 != 0 {
            return Err(Error::Invalid("unsafe socket directory"));
        }
        let mut owner = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .custom_flags(libc::O_CLOEXEC | libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(root.join(format!(".{name}.lock")))?;
        let lock = owner.metadata()?;
        if !lock.is_file() || lock.uid() != uid || lock.nlink() != 1 || lock.mode() & 0o022 != 0 {
            return Err(Error::Invalid("unsafe socket lock file"));
        }
        if unsafe { libc::flock(owner.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
            return Err(io::Error::last_os_error().into());
        }
        let path = root.join(name);
        match fs::symlink_metadata(&path) {
            Ok(existing) => {
                let mut record = Vec::new();
                (&mut owner).take(128).read_to_end(&mut record)?;
                if existing.file_type().is_socket()
                    && existing.uid() == uid
                    && record == owner_record(&existing).as_bytes()
                {
                    fs::remove_file(&path)?;
                }
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e.into()),
        }
        let listener = UnixListener::bind(&path)?;
        let info = fs::symlink_metadata(&path)?;
        let endpoint = Self {
            path,
            owner,
            identity: Some((info.dev(), info.ino())),
        };
        fs::set_permissions(&endpoint.path, Permissions::from_mode(0o600))?;
        let record = owner_record(&fs::symlink_metadata(&endpoint.path)?);
        endpoint.owner.write_all_at(record.as_bytes(), 0)?;
        endpoint.owner.set_len(record.len() as u64)?;
        listener.set_nonblocking(true)?;
        Ok((endpoint, listener))
    }
    pub fn unlink(&mut self) -> io::Result<()> {
        match fs::symlink_metadata(&self.path) {
            Ok(m) if m.file_type().is_socket() && self.identity == Some((m.dev(), m.ino())) => {
                fs::remove_file(&self.path)?
            }
            Ok(_) => {}
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e),
        }
        self.identity = None;
        Ok(())
    }
}
impl Drop for Endpoint {
    fn drop(&mut self) {
        if self.identity.is_some() {
            let _ = self.unlink();
        }
    }
}

pub(crate) fn same_user(socket: &UnixStream) -> io::Result<()> {
    let mut credentials = std::mem::MaybeUninit::<libc::ucred>::uninit();
    let mut len = size_of::<libc::ucred>() as libc::socklen_t;
    if unsafe {
        libc::getsockopt(
            socket.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            credentials.as_mut_ptr().cast(),
            &mut len,
        )
    } != 0
    {
        return Err(io::Error::last_os_error());
    }
    if len as usize != size_of::<libc::ucred>()
        || unsafe { credentials.assume_init().uid != libc::getuid() }
    {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "local control peer belongs to another user",
        ));
    }
    Ok(())
}
