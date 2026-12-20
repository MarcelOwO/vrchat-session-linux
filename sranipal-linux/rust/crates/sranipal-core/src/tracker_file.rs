//! Per-tracker user state shared by calibration and gaze-rate settings.
use sha2::{Digest, Sha256};
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

pub(crate) fn serial_path(directory: &Path, serial: &str, suffix: &str) -> PathBuf {
    directory.join(format!("{:x}{suffix}", Sha256::digest(serial.as_bytes())))
}

/// Read from one opened inode, even while other writers replace the path.
/// Returns up to `max_bytes`, including any overlength sentinel the caller requests.
pub(crate) fn read_snapshot<E: From<io::Error>>(
    path: &Path,
    max_bytes: u64,
    not_regular: E,
) -> Result<Vec<u8>, E> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOCTTY | libc::O_CLOEXEC)
        .open(path)?;
    let metadata = file.metadata()?;
    if metadata.is_dir() {
        return Err(io::Error::from_raw_os_error(libc::EISDIR).into());
    }
    if !metadata.is_file() {
        return Err(not_regular);
    }
    let mut bytes = Vec::new();
    file.take(max_bytes).read_to_end(&mut bytes)?;
    Ok(bytes)
}

/// The caller owns directory creation and any payload size limits.
pub(crate) fn publish_snapshot(
    path: &Path,
    prefix: &str,
    bytes: &[u8],
    replace: bool,
) -> io::Result<()> {
    let directory = path.parent().unwrap_or(path);
    let mut staged = tempfile::Builder::new()
        .prefix(prefix)
        .suffix(".tmp")
        .make_in(directory, |name| {
            // Return the OS error directly so callers can distinguish e.g. ENOENT.
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(name)
        })?;
    staged.as_file_mut().write_all(bytes)?;
    staged.as_file().sync_all()?;
    if replace {
        staged.persist(path)?;
    } else {
        fs::hard_link(staged.path(), path)?;
        staged.disable_cleanup(true);
        match fs::remove_file(staged.path()) {
            Err(error) if error.kind() != io::ErrorKind::NotFound => return Err(error),
            _ => {}
        }
    }
    Ok(())
}
