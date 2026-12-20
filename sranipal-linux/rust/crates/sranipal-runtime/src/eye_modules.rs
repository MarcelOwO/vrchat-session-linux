//! One producer generation's atomic camera and independently scheduled eye outputs.
use crate::eye_processing::{HostedPrediction, IMAGE_BYTES, IMAGE_PAYLOAD_BYTES};
use sranipal_core::{eye::Version, eye_sdk, gaze::VERBOSE_BYTES};
use std::{
    fs::{File, OpenOptions},
    io::{self, Read},
    ops::Range,
    os::{
        fd::AsRawFd,
        unix::fs::{MetadataExt, OpenOptionsExt},
    },
    path::Path,
};

pub(crate) const NAME: &str = "eye-modules";
pub(crate) const KIND: u32 = u32::from_le_bytes(*b"EYEM");
pub(crate) const WEARABLE_KIND: u32 = u32::from_le_bytes(*b"EYEW");
pub(crate) const WEARABLE_SIZE: usize = eye_sdk::FRAME_BYTES + VERBOSE_BYTES;
const CAMERA_MARKER: &std::ffi::CStr = c"user.sranipal.eye-camera-source.v1";
const CAMERA_RECORD: &std::ffi::CStr = c"user.sranipal.eye-camera-record.v1";
const MARKER: &std::ffi::CStr = c"user.sranipal.eye-module-source.v1";
pub(crate) type Cookie = [u8; 16];
const HEADER: usize = 24;
const MAX_SIZE: usize =
    HEADER + 16 + IMAGE_PAYLOAD_BYTES + 2 * (25 + 8 + VERBOSE_BYTES + IMAGE_BYTES + 30 * 4);

fn invalid() -> io::Error {
    io::Error::new(
        io::ErrorKind::InvalidData,
        "invalid hosted eye module publication",
    )
}

pub(crate) fn mark(file: &File, cookie: &Cookie) -> io::Result<()> {
    set_attr(file, MARKER, cookie)
}
pub(crate) fn mark_camera(file: &File, cookie: &Cookie) -> io::Result<()> {
    set_attr(file, CAMERA_MARKER, cookie)
}
fn set_attr(file: &File, name: &std::ffi::CStr, bytes: &[u8]) -> io::Result<()> {
    if unsafe {
        libc::fsetxattr(
            file.as_raw_fd(),
            name.as_ptr(),
            bytes.as_ptr().cast(),
            bytes.len(),
            0,
        )
    } < 0
    {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}
pub(crate) fn cookie(file: &File) -> io::Result<Option<Cookie>> {
    get_attr(file, MARKER)
}
pub(crate) fn camera_cookie(file: &File) -> io::Result<Option<Cookie>> {
    get_attr(file, CAMERA_MARKER)
}
fn get_attr<const N: usize>(file: &File, name: &std::ffi::CStr) -> io::Result<Option<[u8; N]>> {
    let mut bytes = [0; N];
    let n = unsafe {
        libc::fgetxattr(
            file.as_raw_fd(),
            name.as_ptr(),
            bytes.as_mut_ptr().cast(),
            bytes.len(),
        )
    };
    if n < 0 {
        let error = io::Error::last_os_error();
        return if matches!(
            error.raw_os_error(),
            Some(libc::ENODATA | libc::EOPNOTSUPP | libc::ENOSYS)
        ) {
            Ok(None)
        } else {
            Err(error)
        };
    }
    if n as usize != bytes.len() {
        return Err(invalid());
    }
    Ok(Some(bytes))
}

/// Stored on the same temporary inode as the camera body, before the atomic rename.
/// Older stereo hosts still recognize the body and predictor records.
#[derive(Clone, Copy)]
pub(crate) struct CameraRecord {
    pub generation: u64,
    pub revision: u64,
    pub time: u64,
}

impl CameraRecord {
    pub fn write(self, file: &File) -> io::Result<()> {
        let mut bytes = [0; 24];
        for (dst, n) in
            bytes
                .as_chunks_mut::<8>()
                .0
                .iter_mut()
                .zip([self.generation, self.revision, self.time])
        {
            dst.copy_from_slice(&n.to_le_bytes());
        }
        set_attr(file, CAMERA_RECORD, &bytes)
    }

    fn read(file: &File) -> io::Result<Option<Self>> {
        let Some(bytes) = get_attr::<24>(file, CAMERA_RECORD)? else {
            return Ok(None);
        };
        let [generation, revision, time] =
            bytes.as_chunks::<8>().0.try_into().map_err(|_| invalid())?;
        let record = Self {
            generation: u64::from_le_bytes(generation),
            revision: u64::from_le_bytes(revision),
            time: u64::from_le_bytes(time),
        };
        if record.generation == 0 || record.revision == 0 {
            return Err(invalid());
        }
        Ok(Some(record))
    }
}

#[derive(Clone)]
pub(crate) struct Published {
    pub prediction: HostedPrediction,
    pub revision: u64,
    pub time: u64,
}

pub(crate) fn encode(
    cookie: Cookie,
    camera: &[u8],
    branches: &[Option<Published>; 2],
    out: &mut Vec<u8>,
) -> io::Result<()> {
    if !matches!(camera.len(), IMAGE_PAYLOAD_BYTES | WEARABLE_SIZE)
        || (camera.len() == WEARABLE_SIZE && branches.iter().any(Option::is_some))
    {
        return Err(invalid());
    }
    out.clear();
    out.extend(cookie);
    out.extend(camera);
    for (entry, version) in branches.iter().zip([Version::V1, Version::V2]) {
        let Some(entry) = entry else {
            out.extend(0u64.to_le_bytes());
            continue;
        };
        let p = &entry.prediction;
        if p.generation == 0 || p.version != version || p.image.len() != IMAGE_BYTES {
            return Err(invalid());
        }
        out.extend(p.generation.to_le_bytes());
        out.extend(entry.revision.to_le_bytes());
        out.extend(entry.time.to_le_bytes());
        out.push(match p.mode {
            None => 0,
            Some(false) => 1,
            Some(true) => 2,
        });
        out.extend(p.sequence.to_le_bytes());
        out.extend(p.timestamp.to_le_bytes());
        out.extend(p.verbose);
        out.extend_from_slice(&p.image);
        for value in &p.values[..version.outputs()] {
            out.extend(value.to_le_bytes());
        }
    }
    Ok(())
}

#[derive(Clone)]
struct Record {
    generation: u64,
    revision: u64,
    time: u64,
    mode: Option<bool>,
    fields: Range<usize>,
}
pub(crate) struct Bundle {
    bytes: Vec<u8>,
    records: [Option<Record>; 2],
    pub camera_time: u64,
    camera_record: Option<CameraRecord>,
    camera_size: usize,
}

fn take<'a>(rest: &mut &'a [u8], n: usize) -> io::Result<&'a [u8]> {
    let (head, tail) = rest.split_at_checked(n).ok_or_else(invalid)?;
    *rest = tail;
    Ok(head)
}
fn number(rest: &mut &[u8]) -> io::Result<u64> {
    Ok(u64::from_le_bytes(take(rest, 8)?.try_into().unwrap()))
}

impl Bundle {
    pub fn read(root: &Path, owner: Cookie, camera_time: u64) -> io::Result<Option<Self>> {
        let path = root.join("eye-modules.frame");
        let file = match OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK)
            .open(path)
        {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e),
        };
        let meta = file.metadata()?;
        if !meta.is_file()
            || meta.uid() != unsafe { libc::getuid() }
            || !(HEADER as u64..=MAX_SIZE as u64).contains(&meta.len())
        {
            return Err(invalid());
        }
        let camera_record = CameraRecord::read(&file)?;
        let mut bytes = Vec::with_capacity(meta.len() as usize);
        file.take(MAX_SIZE as u64 + 1).read_to_end(&mut bytes)?;
        if bytes.len() != meta.len() as usize {
            return Err(invalid());
        }
        let mut rest = bytes.as_slice();
        if take(&mut rest, 8)? != b"SRLINUX1" {
            return Err(invalid());
        }
        let camera_size = match u32::from_le_bytes(take(&mut rest, 4)?.try_into().unwrap()) {
            KIND => IMAGE_PAYLOAD_BYTES,
            WEARABLE_KIND => WEARABLE_SIZE,
            _ => return Err(invalid()),
        };
        if take(&mut rest, 4)? != ((bytes.len() - HEADER) as u32).to_le_bytes() {
            return Err(invalid());
        }
        let stamp = number(&mut rest)?;
        if take(&mut rest, 16)? != owner || stamp < camera_time {
            return Ok(None);
        }
        let camera = take(&mut rest, camera_size)?;
        eye_sdk::validate_frame(camera[..eye_sdk::FRAME_BYTES].try_into().unwrap())
            .map_err(|_| invalid())?;
        eye_sdk::validate_verbose(
            camera[eye_sdk::FRAME_BYTES..eye_sdk::FRAME_BYTES + VERBOSE_BYTES]
                .try_into()
                .unwrap(),
        )
        .map_err(|_| invalid())?;
        let mut records = [None, None];
        for (slot, version) in records.iter_mut().zip([Version::V1, Version::V2]) {
            let generation = number(&mut rest)?;
            if generation == 0 {
                continue;
            }
            let revision = number(&mut rest)?;
            let time = number(&mut rest)?;
            let mode = match take(&mut rest, 1)?[0] {
                0 => None,
                1 => Some(false),
                2 => Some(true),
                _ => return Err(invalid()),
            };
            let start = bytes.len() - rest.len();
            let fields = take(
                &mut rest,
                8 + VERBOSE_BYTES + IMAGE_BYTES + version.outputs() * 4,
            )?;
            eye_sdk::validate_verbose(fields[8..8 + VERBOSE_BYTES].try_into().unwrap())
                .map_err(|_| invalid())?;
            if fields[8 + VERBOSE_BYTES + IMAGE_BYTES..]
                .as_chunks::<4>()
                .0
                .iter()
                .any(|v| !f32::from_le_bytes(*v).is_finite())
            {
                return Err(invalid());
            }
            *slot = Some(Record {
                generation,
                revision,
                time,
                mode,
                fields: start..start + fields.len(),
            });
        }
        if !rest.is_empty() || (camera_size == WEARABLE_SIZE && records.iter().any(Option::is_some))
        {
            return Err(invalid());
        }
        Ok(Some(Self {
            bytes,
            records,
            camera_time: stamp,
            camera_record,
            camera_size,
        }))
    }

    pub fn camera(&self) -> &[u8] {
        &self.bytes[HEADER + 16..HEADER + 16 + self.camera_size]
    }

    pub fn output(&self, kind: i32, read: HostedRead) -> Option<ModuleData> {
        if kind == 11 {
            let record = self.camera_record?;
            if record.generation != read.generation || record.time < read.initialized_ns {
                return None;
            }
            return Some(ModuleData {
                payload: self.camera().to_vec(),
                revision: record.revision,
                time: record.time,
                mode: None,
            });
        }
        let version = match kind {
            12 => Version::V1,
            14 => Version::V2,
            _ => return None,
        };
        let record = self.records[usize::from(version == Version::V2)].as_ref()?;
        if record.generation != read.generation || record.time < read.initialized_ns {
            return None;
        }
        let fields = &self.bytes[record.fields.clone()];
        let (metadata, rest) = fields.split_at(8);
        let (_, rest) = rest.split_at(VERBOSE_BYTES);
        let (image, values) = rest.split_at(IMAGE_BYTES);
        // The SDK reads current camera gaze first and then the predictor metadata,
        // weights and preview. A resumed predictor may refer to an older capture.
        let mut payload = self.camera().to_vec();
        payload[4..12].copy_from_slice(metadata);
        let aux = &mut payload[eye_sdk::FRAME_BYTES..];
        let legacy = VERBOSE_BYTES + 24;
        aux[legacy..legacy + IMAGE_BYTES].copy_from_slice(image);
        if version == Version::V1 {
            aux[VERBOSE_BYTES..legacy].copy_from_slice(values);
        } else {
            aux[legacy + IMAGE_BYTES..].copy_from_slice(values);
            let (weights, _) = values.as_chunks::<4>();
            let values = std::array::from_fn(|n| f32::from_le_bytes(weights[n]));
            let mut frame = [0; eye_sdk::FRAME_BYTES];
            frame[4..12].copy_from_slice(metadata);
            frame[16..16 + VERBOSE_BYTES].copy_from_slice(&aux[..VERBOSE_BYTES]);
            payload[..eye_sdk::FRAME_BYTES]
                .copy_from_slice(&eye_sdk::replace_expressions(&frame, &values).ok()?);
        }
        Some(ModuleData {
            payload,
            revision: record.revision,
            time: record.time,
            mode: record.mode,
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct HostedRead {
    pub generation: u64,
    pub initialized_ns: u64,
}

pub(crate) struct ModuleData {
    pub payload: Vec<u8>,
    pub revision: u64,
    pub time: u64,
    pub mode: Option<bool>,
}
