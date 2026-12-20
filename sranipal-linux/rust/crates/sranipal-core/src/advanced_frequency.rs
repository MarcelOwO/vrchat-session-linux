//! Linux per-tracker storage and advertised mode selection for advanced gaze rates.
use crate::tracker_file;
use std::fs;
use std::io;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};

/// `directory` is the user's frequency directory, normally under XDG_STATE_HOME.
pub fn local_path(directory: &Path, serial: &str) -> io::Result<PathBuf> {
    if serial.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Tracker settings require a device serial",
        ));
    }
    Ok(tracker_file::serial_path(directory, serial, ".bin"))
}

pub fn load(path: &Path) -> io::Result<Option<u32>> {
    let not_regular = io::Error::new(
        io::ErrorKind::InvalidInput,
        "Saved frequency must be a regular file",
    );
    let bytes = match tracker_file::read_snapshot(path, 5, not_regular) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
        result => result?,
    };
    let record = bytes.try_into().map_err(|_| {
        io::Error::new(
            io::ErrorKind::InvalidData,
            "Invalid saved advanced output frequency",
        )
    })?;
    Ok(Some(u32::from_le_bytes(record)))
}

pub fn save(path: &Path, hz: u32) -> io::Result<()> {
    if let Some(directory) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        if !directory.is_dir() {
            // Match pathlib mkdir(parents=True, mode=0700): intermediate directories
            // follow the usual umask; the immediate settings directory is private.
            if let Some(parent) = directory.parent() {
                fs::create_dir_all(parent)?;
            }
            match fs::DirBuilder::new().mode(0o700).create(directory) {
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists && directory.is_dir() => {}
                result => result?,
            }
        }
    }
    tracker_file::publish_snapshot(path, ".frequency-", &hz.to_le_bytes(), true)
}

/// The first advertised pair for the requested rate decides selection.
/// A zero mode in that slot takes precedence over all later duplicates.
pub fn select_mode(pairs: &[(u32, u32)], hz: u32) -> Option<u32> {
    pairs
        .iter()
        .find(|(_, advertised)| *advertised == hz)
        .map(|&(mode, _)| mode)
        .filter(|&mode| mode != 0)
}

#[cfg(test)]
mod tests;
