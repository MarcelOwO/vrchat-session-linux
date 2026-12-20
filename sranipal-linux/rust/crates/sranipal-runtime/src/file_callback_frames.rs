//! Read atomic SDK frame publications for synchronous getters and callback subscribers.
mod sync;
pub(crate) use crate::eye_modules::HostedRead;
use crate::{
    eye_processing::{IMAGE_BYTES, IMAGE_PAYLOAD_BYTES},
    master_wire::field_sizes,
};
use sranipal_core::{eye_sdk, gaze::VERBOSE_BYTES, lip::Version};
use sranipal_v4l2::sys::{Kernel, System};
use std::{
    fs::OpenOptions,
    io::{self, Read},
    os::{
        fd::AsRawFd,
        unix::fs::{MetadataExt, OpenOptionsExt},
    },
    path::{Path, PathBuf},
};
pub(crate) use sync::{
    eye_hosted_camera_capable, eye_hosted_capable, eye_image_capability, read_snapshot_body,
    EyeReadTarget,
};
pub use sync::{eye_wearable_only, family_ready, read_eye_snapshot, read_sdk_fields, EyeSnapshot};

const HEADER_BYTES: usize = 24;
const MAX_AGE_NS: u64 = 500_000_000;
const SDK_VERBOSE_START: usize = 16;
const LEGACY_END: usize = VERBOSE_BYTES + 6 * 4;
const IMAGE_END: usize = LEGACY_END + IMAGE_BYTES;
const FACIAL_PIXELS: usize = 800 * 400;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Format {
    Eye,
    Lip(Version),
}

impl Format {
    fn filename(self) -> &'static str {
        match self {
            Self::Eye => "eye.frame",
            Self::Lip(Version::V1) => "lip-v1.frame",
            Self::Lip(Version::V2) => "lip.frame",
        }
    }

    fn code(self) -> u32 {
        match self {
            Self::Eye => 2,
            Self::Lip(Version::V1) => 4,
            Self::Lip(Version::V2) => 3,
        }
    }

    fn sdk_size(self) -> usize {
        match self {
            Self::Eye => eye_sdk::FRAME_BYTES,
            Self::Lip(version) => 8 + 4 * version.visible_outputs(),
        }
    }

    fn permits_size(self, size: usize) -> bool {
        let base = self.sdk_size();
        size == base
            || match self {
                Self::Eye => {
                    size == base + VERBOSE_BYTES
                        || size == base + IMAGE_END
                        || size == IMAGE_PAYLOAD_BYTES
                }
                Self::Lip(_) => size == base + FACIAL_PIXELS,
            }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Identity {
    device: u64,
    inode: u64,
    stamp: u64,
    size: usize,
}

fn fresh_at(stamp: u64, now: u64) -> bool {
    now.checked_sub(stamp).is_some_and(|age| age <= MAX_AGE_NS)
}

struct Source {
    owner: Option<crate::eye_modules::Cookie>,
    camera_owner: Option<crate::eye_modules::Cookie>,
    prediction_modes: [Option<bool>; 2],
    format: Format,
    path: PathBuf,
    bytes: Vec<u8>,
}

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

impl Source {
    fn new(root: &Path, format: Format) -> Self {
        Self {
            format,
            path: root.join(format.filename()),
            owner: None,
            camera_owner: None,
            prediction_modes: [None; 2],
            bytes: Vec::new(),
        }
    }

    fn read(
        &mut self,
        seen: Option<Identity>,
        include_auxiliary: bool,
        clock: &impl Fn() -> io::Result<u64>,
    ) -> io::Result<Option<Identity>> {
        // The writer releases the old inode immediately after a successful rename.
        // A reader that opened it just before the rename can try the current one.
        for _ in 0..2 {
            match self.read_inode(seen, include_auxiliary, clock) {
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => continue,
                result => return result,
            }
        }
        Ok(None)
    }

    fn read_inode(
        &mut self,
        seen: Option<Identity>,
        include_auxiliary: bool,
        clock: &impl Fn() -> io::Result<u64>,
    ) -> io::Result<Option<Identity>> {
        // Check the opened inode. A producer may replace the pathname at any time.
        let mut file = match OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC)
            .open(&self.path)
        {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e),
        };
        let meta = file.metadata()?;
        if !meta.is_file() || meta.uid() != unsafe { libc::getuid() } {
            return Err(invalid("expected a same-user regular frame file"));
        }
        let mut header = [0u8; HEADER_BYTES];
        file.read_exact(&mut header)?;
        let code = u32::from_le_bytes(header[8..12].try_into().unwrap());
        let size = u32::from_le_bytes(header[12..16].try_into().unwrap()) as usize;
        let stamp = u64::from_le_bytes(header[16..24].try_into().unwrap());
        if &header[..8] != b"SRLINUX1"
            || self.format.code() != code
            || !self.format.permits_size(size)
            || meta.len() != HEADER_BYTES as u64 + size as u64
        {
            return Err(invalid("invalid published frame header or length"));
        }
        let identity = Identity {
            device: meta.dev(),
            inode: meta.ino(),
            stamp,
            size,
        };
        let now = clock()?;
        self.camera_owner = if self.format == Format::Eye
            && matches!(
                size,
                IMAGE_PAYLOAD_BYTES | crate::eye_modules::WEARABLE_SIZE
            ) {
            crate::eye_modules::camera_cookie(&file)?
        } else {
            None
        };
        let live = if self.camera_owner.is_some() {
            // Every v2 producer locks its frame before publishing its pathname.
            // A failed owner or replaced inode releases that lock in the kernel.
            if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_SH | libc::LOCK_NB) } == 0 {
                if std::fs::symlink_metadata(&self.path)
                    .is_ok_and(|current| (current.dev(), current.ino()) != (meta.dev(), meta.ino()))
                {
                    return Err(io::ErrorKind::WouldBlock.into());
                }
                false
            } else {
                let error = io::Error::last_os_error();
                if error.kind() != io::ErrorKind::WouldBlock {
                    return Err(error);
                }
                stamp <= now
            }
        } else {
            fresh_at(stamp, now)
        };
        if !live || seen == Some(identity) {
            return Ok(None);
        }
        // Size is an exact supported layout before any allocation or body read.
        // Readiness and SDK metadata reads do not need large camera previews.
        // The wearable layout always validates the repeated measurement bytes.
        let base = self.format.sdk_size();
        let wearable = self.format == Format::Eye && size == base + VERBOSE_BYTES;
        self.bytes.resize(
            if include_auxiliary || wearable {
                size
            } else {
                base
            },
            0,
        );
        file.read_exact(&mut self.bytes)?;
        match self.format {
            Format::Eye => {
                self.owner = if size == IMAGE_PAYLOAD_BYTES {
                    crate::eye_modules::cookie(&file)?
                } else {
                    None
                };
                self.prediction_modes = if size == IMAGE_PAYLOAD_BYTES {
                    crate::eye_projection::Prediction::apply(&file, &mut self.bytes)?
                } else {
                    [None; 2]
                };
                let (sdk, aux) = self.bytes.split_at(eye_sdk::FRAME_BYTES);
                eye_sdk::validate_frame(sdk.try_into().unwrap())
                    .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
                if aux.len() == VERBOSE_BYTES
                    && aux != &sdk[SDK_VERBOSE_START..SDK_VERBOSE_START + VERBOSE_BYTES]
                {
                    return Err(invalid(
                        "wearable-only auxiliary data differs from the measured eye frame",
                    ));
                }
            }
            Format::Lip(_) => {
                let (weights, _) = self.bytes[8..self.format.sdk_size()].as_chunks::<4>();
                if weights
                    .iter()
                    .any(|word| !f32::from_le_bytes(*word).is_finite())
                {
                    return Err(invalid("nonfinite SDK lip weight"));
                }
            }
        }
        Ok(Some(identity))
    }

    /// SDK field ordering shared by polling and callbacks. An absent preview or
    /// prediction has no field data, even if the surrounding SDK frame is valid.
    fn module_owner(&self, kind: i32) -> Option<crate::eye_modules::Cookie> {
        if kind == 11 {
            self.camera_owner
        } else {
            self.owner
        }
    }

    fn field(&self, kind: i32, field: u16) -> Option<&[u8]> {
        let (sdk, aux) = self.bytes.split_at(self.format.sdk_size());
        match (kind, field) {
            (9, 0) | (10 | 15, 1) => aux.get(..FACIAL_PIXELS),
            (9, 1) | (10 | 15, 2) => sdk.get(..4),
            (9, 2) | (10 | 15, 3) => sdk.get(4..8),
            (10 | 15, 0) => sdk.get(8..),
            (11, 0) | (12 | 14, 1) => aux.get(LEGACY_END..IMAGE_END),
            (11, 1) | (12 | 14, 2) => sdk.get(4..8),
            (11, 2) | (12 | 14, 3) => sdk.get(8..12),
            (11, 3) => aux.get(..VERBOSE_BYTES),
            (12, 0) => aux.get(VERBOSE_BYTES..LEGACY_END),
            (14, 0) if self.bytes.len() == IMAGE_PAYLOAD_BYTES => aux.get(IMAGE_END..),
            _ => None,
        }
    }

    fn prediction_mode(&self, kind: i32) -> Option<bool> {
        match kind {
            12 => self.prediction_modes[0],
            14 => self.prediction_modes[1],
            _ => None,
        }
    }

    fn wearable_only(&self) -> bool {
        self.format == Format::Eye && self.bytes.len() == eye_sdk::FRAME_BYTES + VERBOSE_BYTES
    }

    /// Build the fixed-width concatenation sent by the module, preserving SDK padding.
    fn project(&self, kind: i32, out: &mut Vec<u8>) -> bool {
        out.clear();
        for field in 0..field_sizes(kind).expect("validated callback kind").len() {
            if let Some(bytes) = self.field(kind, field as u16) {
                out.extend_from_slice(bytes);
            } else if kind == 11 && field == 0 && self.wearable_only() {
                // The camera callback reserves an image slot even in wearable mode.
                out.resize(IMAGE_BYTES, 0);
            } else {
                return false;
            }
        }
        true
    }
}

#[derive(Clone, Copy)]
struct Position {
    source: usize,
    stamp: u64,
}

type PredictionFilter = dyn Fn(u64, Option<bool>) -> bool + Send + Sync;

pub struct FileCallbackCursor {
    kind: i32,
    sources: Vec<Source>,
    prediction_filter: Option<Box<PredictionFilter>>,
    module_generation: Option<Box<dyn Fn() -> Option<HostedRead> + Send + Sync>>,
    seen: [Option<Identity>; 2],
    checkpoint: Option<[Option<Identity>; 2]>,
    previous: Option<Position>,
    pending: Option<Position>,
    // Only the facial camera compares the last acknowledged image across versions.
    previous_camera: Vec<u8>,
    payload: Vec<u8>,
}

impl FileCallbackCursor {
    /// Camera versions are in tie-breaking order (1 for legacy, 2 for modern).
    pub fn new(root: PathBuf, kind: i32, camera_versions: &[i32]) -> io::Result<Self> {
        let sizes = field_sizes(kind).ok_or_else(|| {
            io::Error::new(io::ErrorKind::InvalidInput, "unsupported callback kind")
        })?;
        let inputs = match kind {
            9 => match camera_versions {
                [1] => vec![Format::Lip(Version::V1)],
                [2] => vec![Format::Lip(Version::V2)],
                [1, 2] => vec![Format::Lip(Version::V1), Format::Lip(Version::V2)],
                [2, 1] => vec![Format::Lip(Version::V2), Format::Lip(Version::V1)],
                _ => {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "expected one or two distinct facial camera versions",
                    ))
                }
            },
            10 => vec![Format::Lip(Version::V1)],
            15 => vec![Format::Lip(Version::V2)],
            _ => vec![Format::Eye],
        };
        Ok(Self {
            kind,
            sources: inputs
                .into_iter()
                .map(|format| Source::new(&root, format))
                .collect(),
            seen: [None; 2],
            prediction_filter: None,
            module_generation: None,
            checkpoint: None,
            previous: None,
            pending: None,
            previous_camera: Vec::new(),
            payload: Vec::with_capacity(sizes.iter().sum()),
        })
    }

    pub(crate) fn set_module_generation(
        &mut self,
        current: impl Fn() -> Option<HostedRead> + Send + Sync + 'static,
    ) {
        self.module_generation = Some(Box::new(current));
    }

    pub(crate) fn set_prediction_filter(
        &mut self,
        accepts: impl Fn(u64, Option<bool>) -> bool + Send + Sync + 'static,
    ) {
        self.prediction_filter = Some(Box::new(accepts));
    }

    /// Forget input identities, timestamps and dual-predictor duplication on a producer change.
    pub fn reset(&mut self) {
        self.seen.fill(None);
        self.checkpoint = None;
        self.previous = None;
        self.pending = None;
        self.previous_camera.clear();
    }

    /// Poll for the freshest eligible publication and return its callback body without framing.
    /// Even a skipped publication may update seen identities. Accept a stable read or roll it
    /// back if the source generation changed. Another prepare implicitly accepts the last read.
    pub fn prepare(&mut self) -> io::Result<Option<&[u8]>> {
        self.prepare_with_clock(|| System.now_ns())
    }

    fn prepare_with_clock(
        &mut self,
        clock: impl Fn() -> io::Result<u64>,
    ) -> io::Result<Option<&[u8]>> {
        self.accept();
        self.checkpoint = Some(self.seen);
        let mut newest: Option<Position> = None;
        for (index, source) in self.sources.iter_mut().enumerate() {
            let previous = if self.module_generation.is_some() {
                None
            } else {
                self.seen[index]
            };
            let mut identity = match source.read(previous, true, &clock) {
                Ok(Some(identity)) => identity,
                Ok(None) => continue,
                // The shared facial camera can still read the other predictor's publication.
                Err(_) if self.kind == 9 => continue,
                Err(error) => return Err(error),
            };
            if let (Some(owner), Some(current)) = (
                source.module_owner(self.kind),
                self.module_generation.as_ref(),
            ) {
                let Some(read) = current() else { continue };
                let Some(bundle) = crate::eye_modules::Bundle::read(
                    source.path.parent().unwrap(),
                    owner,
                    identity.stamp,
                )?
                else {
                    continue;
                };
                let Some(frame) = bundle.output(self.kind, read) else {
                    continue;
                };
                identity = Identity {
                    device: u64::from_le_bytes(owner[..8].try_into().unwrap()),
                    inode: frame.revision,
                    stamp: frame.time,
                    size: frame.payload.len(),
                };
                source.bytes = frame.payload;
                source.prediction_modes[usize::from(self.kind == 14)] = frame.mode;
            }
            if self.seen[index] == Some(identity) {
                continue;
            }
            if self
                .prediction_filter
                .as_ref()
                .is_some_and(|accepts| !accepts(identity.stamp, source.prediction_mode(self.kind)))
            {
                continue;
            }
            self.seen[index] = Some(identity);
            if source.bytes.len() > source.format.sdk_size()
                && newest.is_none_or(|frame| identity.stamp > frame.stamp)
            {
                newest = Some(Position {
                    source: index,
                    stamp: identity.stamp,
                });
            }
        }
        let Some(current) = newest else {
            return Ok(None);
        };
        if self
            .previous
            .is_some_and(|previous| current.stamp < previous.stamp)
        {
            return Ok(None);
        }
        if !self.sources[current.source].project(self.kind, &mut self.payload) {
            return Ok(None);
        }
        self.pending = Some(current);
        if self.kind == 9
            && self
                .previous
                .is_some_and(|previous| previous.source != current.source)
            && self.previous_camera == self.payload
        {
            return Ok(None);
        }
        Ok(Some(&self.payload))
    }

    pub fn accept(&mut self) {
        self.checkpoint = None;
        if let Some(current) = self.pending.take() {
            self.previous = Some(current);
            if self.kind == 9 {
                std::mem::swap(&mut self.payload, &mut self.previous_camera);
            }
        }
    }

    pub fn rollback(&mut self) {
        if let Some(before) = self.checkpoint.take() {
            self.seen = before;
        }
        self.pending = None;
    }
}

#[cfg(test)]
mod tests;
