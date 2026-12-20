//! Cooperative frame-file ownership shared with Python FrameLease. Locks are
//! retained on disk; shutdown removes only this producer's published inodes.
use crate::{
    facial::{Batch, Sink, Versions},
    Error, Result,
};
use std::{
    collections::BTreeMap,
    ffi::CString,
    fs::{self, File},
    io::{self, Read, Write},
    os::{
        fd::{AsRawFd, FromRawFd},
        unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    },
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
};
static TEMP_ID: AtomicU64 = AtomicU64::new(0);
pub mod ports;

#[derive(Default)]
struct FrameAttributes<'a> {
    owner: Option<crate::eye_modules::Cookie>,
    camera_owner: Option<crate::eye_modules::Cookie>,
    camera_record: Option<crate::eye_modules::CameraRecord>,
    prediction: Option<&'a crate::eye_projection::Prediction>,
}

pub struct Publisher {
    directory: File,
    locks: Vec<File>,
    names: &'static [&'static str],
    owned: BTreeMap<&'static str, (u64, u64)>,
    preview: bool,
    closed: bool,
}
fn open_at(dir: &File, name: &str, flags: i32) -> io::Result<File> {
    let name = CString::new(name)?;
    let fd = unsafe {
        libc::openat(
            dir.as_raw_fd(),
            name.as_ptr(),
            flags | libc::O_CLOEXEC | libc::O_NOFOLLOW,
            0o600,
        )
    };
    if fd < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(unsafe { File::from_raw_fd(fd) })
    }
}
fn stat_at(dir: &File, name: &str) -> io::Result<Option<libc::stat>> {
    let name = CString::new(name)?;
    let mut st = std::mem::MaybeUninit::uninit();
    let result = unsafe {
        libc::fstatat(
            dir.as_raw_fd(),
            name.as_ptr(),
            st.as_mut_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    if result == 0 {
        return Ok(Some(unsafe { st.assume_init() }));
    }
    let e = io::Error::last_os_error();
    if e.kind() == io::ErrorKind::NotFound {
        Ok(None)
    } else {
        Err(e)
    }
}
fn unlink_at(dir: &File, name: &str) -> io::Result<()> {
    let name = CString::new(name)?;
    if unsafe { libc::unlinkat(dir.as_raw_fd(), name.as_ptr(), 0) } == 0 {
        return Ok(());
    }
    let e = io::Error::last_os_error();
    if e.kind() == io::ErrorKind::NotFound {
        Ok(())
    } else {
        Err(e)
    }
}

fn temporary_at(directory: &File, prefix: &str) -> io::Result<(String, File)> {
    for _ in 0..32 {
        let name = format!(
            ".{prefix}-{}-{}",
            std::process::id(),
            TEMP_ID.fetch_add(1, Ordering::Relaxed)
        );
        match open_at(
            directory,
            &name,
            libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL,
        ) {
            Ok(file) => return Ok((name, file)),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        }
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        format!("cannot create {prefix} temporary file"),
    ))
}

fn replace_at(directory: &File, from: &str, to: &str) -> io::Result<()> {
    let from = CString::new(from)?;
    let to = CString::new(to)?;
    let fd = directory.as_raw_fd();
    if unsafe { libc::renameat(fd, from.as_ptr(), fd, to.as_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// Atomically publish a small discovery record and hold its inode lock.
/// Dropping the descriptor retires only this generation's announcement.
fn publish_locked_record(directory: &File, name: &str, data: &[u8]) -> io::Result<File> {
    let (temp, mut record) = temporary_at(directory, "announcement")?;
    let result = (|| {
        loop {
            if unsafe { libc::flock(record.as_raw_fd(), libc::LOCK_EX) } == 0 {
                break;
            }
            let error = io::Error::last_os_error();
            if error.kind() != io::ErrorKind::Interrupted {
                return Err(error);
            }
        }
        record.write_all(data)?;
        replace_at(directory, &temp, name)
    })();
    if let Err(error) = result {
        let _ = unlink_at(directory, &temp);
        return Err(error);
    }
    Ok(record)
}

/// Only an active producer holds an exclusive lock on its published record.
fn read_locked_record<const SIZE: usize>(path: &Path) -> Option<[u8; SIZE]> {
    let mut file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .ok()?;
    let meta = file.metadata().ok()?;
    if !meta.is_file()
        || meta.uid() != unsafe { libc::getuid() }
        || meta.mode() & 0o022 != 0
        || meta.nlink() != 1
        || meta.len() != SIZE as u64
    {
        return None;
    }
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_SH | libc::LOCK_NB) } == 0
        || io::Error::last_os_error().kind() != io::ErrorKind::WouldBlock
    {
        return None;
    }
    let mut bytes = [0; SIZE];
    file.read_exact(&mut bytes).ok()?;
    Some(bytes)
}

fn private_error() -> Error {
    Error::Invalid(
        "frame directory and locks must be owned by this user and not writable by others",
    )
}
pub fn default_directory() -> Result<PathBuf> {
    if let Some(root) = std::env::var_os("SRANIPAL_LINUX_FRAME_DIR").filter(|s| !s.is_empty()) {
        return Ok(root.into());
    }
    if let Some(root) = std::env::var_os("XDG_RUNTIME_DIR").filter(|s| !s.is_empty()) {
        return Ok(PathBuf::from(root).join("sranipal-linux"));
    }
    Err(Error::Invalid(
        "specify --frame-dir or SRANIPAL_LINUX_FRAME_DIR",
    ))
}
impl Publisher {
    pub fn new(root: &Path, versions: Versions, preview: bool) -> Result<Self> {
        Self::with_names(root, versions.names(), preview)
    }
    fn with_names(root: &Path, names: &'static [&'static str], preview: bool) -> Result<Self> {
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(root)?;
        let directory = fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(root)?;
        let st = directory.metadata()?;
        let uid = unsafe { libc::getuid() };
        if st.uid() != uid || st.mode() & 0o022 != 0 {
            return Err(private_error());
        }
        let mut locks = Vec::new();
        for name in names {
            let file = open_at(
                &directory,
                &format!(".{name}.lock"),
                libc::O_RDWR | libc::O_CREAT,
            )?;
            let st = file.metadata()?;
            if !st.is_file() || st.uid() != uid || st.mode() & 0o022 != 0 || st.nlink() != 1 {
                return Err(private_error());
            }
            if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
                let e = io::Error::last_os_error();
                return if e.kind() == io::ErrorKind::WouldBlock {
                    Err(Error::WriterBusy((*name).into()))
                } else {
                    Err(e.into())
                };
            }
            locks.push(file);
        }
        // A partial lock failure must not remove another writer's frames.
        for name in names {
            let path = format!("{name}.frame");
            if let Some(st) = stat_at(&directory, &path)? {
                if st.st_mode & libc::S_IFMT == libc::S_IFREG && st.st_uid == uid {
                    unlink_at(&directory, &path)?;
                }
            }
        }
        Ok(Self {
            directory,
            locks,
            names,
            owned: BTreeMap::new(),
            preview,
            closed: false,
        })
    }
    fn write_frame(
        &mut self,
        name: &'static str,
        kind: u32,
        payload: &[u8],
        preview: &[u8],
        ns: u64,
        attributes: FrameAttributes,
    ) -> Result<File> {
        let mut header = Vec::with_capacity(24);
        header.extend(b"SRLINUX1");
        header.extend(kind.to_le_bytes());
        header.extend(((payload.len() + preview.len()) as u32).to_le_bytes());
        header.extend(ns.to_le_bytes());
        let (temp, mut file) = temporary_at(&self.directory, "frame")?;
        let result = (|| -> Result<()> {
            file.write_all(&header)?;
            file.write_all(payload)?;
            file.write_all(preview)?;
            if let Some(owner) = attributes.owner {
                crate::eye_modules::mark(&file, &owner)?;
            }
            if let Some(owner) = attributes.camera_owner {
                crate::eye_modules::mark_camera(&file, &owner)?;
                // Readers can distinguish a quiet live camera from a crashed
                // producer even if its last atomic publication remains on disk.
                if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
                    return Err(io::Error::last_os_error().into());
                }
            }
            if let Some(record) = attributes.camera_record {
                record.write(&file)?;
            }
            if let Some(projection) = attributes.prediction {
                projection.write(&file)?;
            }
            let st = file.metadata()?;
            replace_at(&self.directory, &temp, &format!("{name}.frame"))?;
            self.owned.insert(name, (st.dev(), st.ino()));
            Ok(())
        })();
        if result.is_err() {
            let _ = unlink_at(&self.directory, &temp);
        }
        result.map(|()| file)
    }
}
impl Sink for Publisher {
    fn publish(&mut self, batch: &Batch, now_ns: u64) -> Result<()> {
        if self.closed {
            return Err(Error::Closed);
        }
        if batch.legacy.is_some() != self.names.contains(&"lip-v1")
            || batch.modern.is_some() != self.names.contains(&"lip")
        {
            return Err(Error::Invalid("batch versions do not match frame lease"));
        }
        // Validate both payloads before changing either output. Each individual
        // file is atomic; readers can observe adjacent versions between renames.
        let legacy = batch
            .legacy
            .as_ref()
            .map(|_| batch.payload(true, false))
            .transpose()?;
        let modern = batch
            .modern
            .as_ref()
            .map(|_| batch.payload(false, false))
            .transpose()?;
        let preview: &[u8] = if self.preview { &batch.pixels } else { &[] };
        let result = (|| {
            if let Some(raw) = legacy {
                self.write_frame(
                    "lip-v1",
                    4,
                    &raw,
                    preview,
                    now_ns,
                    FrameAttributes::default(),
                )?;
            }
            if let Some(raw) = modern {
                self.write_frame("lip", 3, &raw, preview, now_ns, FrameAttributes::default())?;
            }
            Ok(())
        })();
        if result.is_err() {
            let _ = self.invalidate();
        }
        result
    }
    fn invalidate(&mut self) -> Result<()> {
        let mut error = None;
        for (&name, &identity) in &self.owned {
            let path = format!("{name}.frame");
            let result = (|| -> io::Result<()> {
                if let Some(st) = stat_at(&self.directory, &path)? {
                    if st.st_mode & libc::S_IFMT == libc::S_IFREG
                        && (st.st_dev, st.st_ino) == identity
                    {
                        unlink_at(&self.directory, &path)?;
                    }
                }
                Ok(())
            })();
            if let Err(e) = result {
                error.get_or_insert(e);
            }
        }
        // Retain ownership after a cleanup error so close can retry.
        if let Some(e) = error {
            return Err(e.into());
        }
        self.owned.clear();
        Ok(())
    }
    fn close(&mut self) -> Result<()> {
        if self.closed {
            return Ok(());
        }
        let result = self.invalidate();
        self.closed = true;
        self.locks.clear();
        result
    }
}
impl Drop for Publisher {
    fn drop(&mut self) {
        let _ = self.close();
    }
}

mod eye;
pub(crate) use eye::announced_camera_images;
pub use eye::EyePublisher;

const FACIAL_READY: &[u8; 8] = b"SRLIPC01";

pub(crate) fn announced_facial_camera(root: &Path, kind: i32) -> bool {
    let names: &[&str] = match kind {
        9 => &["lip-both.ready", "lip-v1.ready", "lip.ready"],
        10 => &["lip-both.ready", "lip-v1.ready"],
        15 => &["lip-both.ready", "lip.ready"],
        _ => return false,
    };
    names
        .iter()
        .any(|name| read_locked_record(&root.join(name)).as_ref() == Some(FACIAL_READY))
}

/// Publishes the SDK files first, then sends one copy of the original image
/// and prediction to subscribers that maintain their own module histories.
pub struct FacialOutputs {
    files: Publisher,
    waiting_for_first_frame: Option<File>,
    server: Option<crate::hosted_input::FacialInputServer>,
    generation: u64,
    hook_errors: u64,
    last_hook_error: Option<String>,
}

impl FacialOutputs {
    pub fn new(files: Publisher, directory: &Path, source_id: &str, hosted: bool) -> Result<Self> {
        let server = hosted
            .then(|| crate::hosted_input::FacialInputServer::start(directory, source_id))
            .transpose()?;
        Ok(Self {
            files,
            waiting_for_first_frame: None,
            server,
            generation: 0,
            hook_errors: 0,
            last_hook_error: None,
        })
    }
    pub fn begin_generation(&mut self) -> Result<()> {
        if let Some(server) = &mut self.server {
            self.generation = server.next_generation()?;
        }
        // The camera is open and inference is configured. SDK clients can
        // initialize now, while data getters still require an actual frame.
        let name = match self.files.names {
            ["lip"] => "lip.ready",
            ["lip-v1"] => "lip-v1.ready",
            ["lip", "lip-v1"] => "lip-both.ready",
            _ => return Err(Error::Invalid("expected a facial SDK publication")),
        };
        self.waiting_for_first_frame = Some(publish_locked_record(
            &self.files.directory,
            name,
            FACIAL_READY,
        )?);
        Ok(())
    }
    pub fn hosted_status(&self) -> Option<serde_json::Value> {
        self.server.as_ref().map(|server| serde_json::json!({
            "server": server.snapshot(), "hook_errors": self.hook_errors, "last_hook_error": self.last_hook_error
        }))
    }
}

impl Sink for FacialOutputs {
    fn publish(&mut self, batch: &Batch, now_ns: u64) -> Result<()> {
        let publication = self.files.publish(batch, now_ns);
        self.waiting_for_first_frame = None;
        publication?;
        if let Some(server) = &mut self.server {
            if let Err(e) = server.publish(batch, now_ns, self.generation) {
                self.hook_errors += 1;
                self.last_hook_error = Some(e.to_string());
            }
        }
        Ok(())
    }
    fn invalidate(&mut self) -> Result<()> {
        self.waiting_for_first_frame = None;
        if let Some(server) = &mut self.server {
            server.retire_generation();
        }
        self.files.invalidate()
    }
    fn close(&mut self) -> Result<()> {
        self.waiting_for_first_frame = None;
        let files = self.files.close();
        let server = self.server.as_mut().map(|s| s.close()).transpose();
        files?;
        server.map(|_| ())
    }
}

#[cfg(test)]
mod tests;
