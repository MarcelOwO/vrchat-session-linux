//! Read and publish user-selected calibration files on Linux.
use super::profile::{MAX_ARCHIVE_BYTES, MAX_WINDOWS_FILE_BYTES};
use crate::tracker_file;
use std::fmt;
use std::io;
use std::path::{Path, PathBuf};

/// Path used by the Python and Rust runtimes for an identified tracker's local archive.
pub fn local_archive_path(directory: &Path, serial: &str) -> PathBuf {
    tracker_file::serial_path(directory, serial, ".json")
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FileKind {
    Archive,
    Windows,
}

impl FileKind {
    fn limit(self) -> usize {
        match self {
            Self::Archive => MAX_ARCHIVE_BYTES,
            Self::Windows => MAX_WINDOWS_FILE_BYTES,
        }
    }
}

#[derive(Debug)]
pub enum ReadError {
    Io(io::Error),
    NotRegular(FileKind),
    TooLarge(FileKind),
}

impl From<io::Error> for ReadError {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

impl fmt::Display for ReadError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io(error) => error.fmt(formatter),
            Self::NotRegular(FileKind::Archive) => {
                formatter.write_str("Calibration archive must be a regular file")
            }
            Self::NotRegular(FileKind::Windows) => {
                formatter.write_str("Windows calibration profile must be a regular file")
            }
            Self::TooLarge(FileKind::Archive) => {
                formatter.write_str("Archive exceeds storage budget")
            }
            Self::TooLarge(FileKind::Windows) => {
                formatter.write_str("Calibration profile exceeds file budget")
            }
        }
    }
}

impl std::error::Error for ReadError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Io(error) => Some(error),
            _ => None,
        }
    }
}

/// Inspect the open file descriptor so concurrent replacement cannot change
/// which file is read. A FIFO without a writer must not block the eye service.
pub fn read(path: &Path, kind: FileKind) -> Result<Vec<u8>, ReadError> {
    let limit = kind.limit();
    let bytes = tracker_file::read_snapshot(path, limit as u64 + 1, ReadError::NotRegular(kind))?;
    if bytes.len() > limit {
        return Err(ReadError::TooLarge(kind));
    }
    Ok(bytes)
}

/// Publish a complete encoded archive. The destination directory must exist,
/// and concurrent exclusive saves can publish only one snapshot.
pub fn save_archive(path: &Path, encoded: &[u8], replace: bool) -> io::Result<()> {
    if encoded.len() > MAX_ARCHIVE_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            ReadError::TooLarge(FileKind::Archive),
        ));
    }
    tracker_file::publish_snapshot(path, ".calibration-", encoded, replace)
}

#[cfg(test)]
mod tests;
