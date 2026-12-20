//! Linux SDK endpoint discovery. Only a locked record advertises a live host.
use std::{
    fs::{self, File},
    io,
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::Path,
};

pub enum PortFamily {
    Eye,
    Lip,
}

pub struct PortAnnouncement {
    // Closing this descriptor releases only this generation's flock.
    _record: File,
}

impl PortAnnouncement {
    pub fn publish(root: &Path, family: PortFamily, master: u16, alive: u16) -> io::Result<Self> {
        if master == 0 || alive == 0 || master == alive {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "expected distinct bound SDK ports",
            ));
        }
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(root)?;
        // A configured symlink is accepted by both the Python writer and SDK
        // reader. Pin its target and validate that exact inode before writing.
        let directory = fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_CLOEXEC)
            .open(root)?;
        let meta = directory.metadata()?;
        if meta.uid() != unsafe { libc::getuid() } || meta.mode() & 0o022 != 0 {
            return Err(io::Error::from_raw_os_error(libc::EACCES));
        }
        let target = match family {
            PortFamily::Eye => "eye.ports",
            PortFamily::Lip => "lip.ports",
        };
        let mut bytes = *b"SRPORT01\0\0\0\0";
        bytes[8..10].copy_from_slice(&master.to_le_bytes());
        bytes[10..].copy_from_slice(&alive.to_le_bytes());
        let record = super::publish_locked_record(&directory, target, &bytes)?;
        Ok(Self { _record: record })
    }
}
