//! Host calibration profile I/O. A visitor receives one decoded file snapshot.
use sranipal_core::calibration::{
    profile::{self, Archive, StartupAction, WindowsProfile},
    profile_file::{self, FileKind, ReadError},
};
use std::{
    ffi::{c_void, OsStr},
    io,
    os::unix::ffi::OsStrExt,
    panic::{catch_unwind, AssertUnwindSafe},
    path::Path,
    ptr, slice, str,
};

#[derive(Clone, Copy)]
#[repr(C)]
pub struct Bytes {
    data: *const u8,
    len: usize,
}

impl Bytes {
    fn view(bytes: &[u8]) -> Self {
        Self {
            data: bytes.as_ptr(),
            len: bytes.len(),
        }
    }

    // Callers provide a readable span for the duration of the external call.
    unsafe fn read<'a>(self) -> Result<&'a [u8], Failure> {
        if self.len == 0 {
            return Ok(&[]);
        }
        if self.data.is_null()
            || self.len > isize::MAX as usize
            || (self.data as usize).checked_add(self.len).is_none()
        {
            return Err(Failure::Argument);
        }
        Ok(slice::from_raw_parts(self.data, self.len))
    }

    unsafe fn text<'a>(self) -> Result<&'a str, Failure> {
        str::from_utf8(self.read()?).map_err(|_| Failure::Argument)
    }

    unsafe fn optional_text<'a>(self) -> Result<Option<&'a str>, Failure> {
        if self.data.is_null() && self.len == 0 {
            Ok(None)
        } else {
            self.text().map(Some)
        }
    }

    unsafe fn path<'a>(self) -> Result<&'a Path, Failure> {
        let raw = self.read()?;
        if raw.contains(&0) {
            return Err(Failure::Invalid("embedded null byte".into()));
        }
        Ok(Path::new(OsStr::from_bytes(raw)))
    }
}

#[repr(C)]
pub struct Record {
    identity: Bytes,
    blob: Bytes,
    metadata: Bytes,
    has_id: u32,
    profile_id: u32,
}

#[repr(C)]
pub struct ErrorDetail {
    os_errno: i32,
    text: [u8; 256],
}

enum Failure {
    Argument,
    Invalid(String),
    Io(io::Error),
    Visitor,
}

impl From<profile::Error> for Failure {
    fn from(error: profile::Error) -> Self {
        Self::Invalid(error.to_string())
    }
}

impl From<ReadError> for Failure {
    fn from(error: ReadError) -> Self {
        match error {
            ReadError::Io(error) => Self::Io(error),
            other => Self::Invalid(other.to_string()),
        }
    }
}

// Archive keeps at most 512 Unicode scalar values. Bound the UTF-8 allocation
// before cloning a caller-owned serial into an owned Archive.
fn archive_serial(serial: &str) -> Result<&str, Failure> {
    if serial.len() > 4 * 512 {
        Err(Failure::Invalid(
            "A stable device identity is required".into(),
        ))
    } else {
        Ok(serial)
    }
}

fn optional_id(present: u32, id: u32) -> Result<Option<u32>, Failure> {
    match present {
        0 => Ok(None),
        1 => Ok(Some(id)),
        _ => Err(Failure::Argument),
    }
}

fn flag(value: u32) -> Result<bool, Failure> {
    match value {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Failure::Argument),
    }
}

unsafe fn boundary(
    detail: *mut ErrorDetail,
    operation: impl FnOnce() -> Result<(), Failure>,
) -> i32 {
    if detail.is_null() || !detail.is_aligned() {
        return 1;
    }
    let mut out = ErrorDetail {
        os_errno: 0,
        text: [0; 256],
    };
    let code = match catch_unwind(AssertUnwindSafe(operation)) {
        Ok(Ok(())) => 0,
        Ok(Err(Failure::Argument)) => 1,
        Ok(Err(Failure::Invalid(message))) => {
            let mut count = message.len().min(out.text.len() - 1);
            while !message.is_char_boundary(count) {
                count -= 1;
            }
            out.text[..count].copy_from_slice(&message.as_bytes()[..count]);
            2
        }
        Ok(Err(Failure::Io(error))) => {
            out.os_errno = error.raw_os_error().unwrap_or(5); // EIO on Linux
            3
        }
        Ok(Err(Failure::Visitor)) => 4,
        Err(_) => 5,
    };
    detail.write(out);
    code
}

type Visitor = unsafe extern "C" fn(*const Record, *mut c_void) -> i32;

unsafe fn emit(
    archive: &Archive,
    metadata: &[u8],
    profile_id: Option<u32>,
    visit: Visitor,
    context: *mut c_void,
) -> Result<(), Failure> {
    let record = Record {
        identity: Bytes::view(archive.device_identity().as_bytes()),
        blob: Bytes::view(archive.blob()),
        metadata: Bytes::view(metadata),
        has_id: u32::from(profile_id.is_some()),
        profile_id: profile_id.unwrap_or_default(),
    };
    if visit(&record, context) == 0 {
        Ok(())
    } else {
        Err(Failure::Visitor)
    }
}

#[no_mangle]
pub extern "C" fn srl_profile_abi_version() -> u32 {
    1
}

/// Read a Linux archive, or import a Windows profile from a file or in-memory bytes.
/// # Safety
/// All incoming spans and the aligned error output must cover their extents
/// and be disjoint. The visitor/context follow the public header lifetime.
#[no_mangle]
pub unsafe extern "C" fn srl_profile_load(
    kind: u32,
    source: Bytes,
    identity: Bytes,
    require_bound: u32,
    visitor: Option<Visitor>,
    context: *mut c_void,
    detail: *mut ErrorDetail,
) -> i32 {
    boundary(detail, || {
        let visit = visitor.ok_or(Failure::Argument)?;
        let bound = flag(require_bound)?;
        let identity = identity.optional_text()?;
        match kind {
            1 => {
                let data = profile_file::read(source.path()?, FileKind::Archive)?;
                let archive = Archive::decode(&data)?;
                if let Some(expected) = identity {
                    archive.check_identity(expected)?;
                }
                if bound {
                    archive.require_bound()?;
                }
                emit(&archive, &[], archive.profile_id(), visit, context)
            }
            2 | 3 if !bound => {
                let serial = archive_serial(identity.ok_or(Failure::Argument)?)?;
                let owned;
                let data = if kind == 2 {
                    owned = profile_file::read(source.path()?, FileKind::Windows)?;
                    &owned
                } else {
                    source.read()?
                };
                let profile = WindowsProfile::decode(data, serial)?;
                emit(
                    &profile.archive,
                    &profile.metadata,
                    Some(profile.profile_id),
                    visit,
                    context,
                )
            }
            _ => Err(Failure::Argument),
        }
    })
}

/// Publish a new archive or atomically replace the destination.
/// # Safety
/// Input spans and error output follow the same contract as srl_profile_load.
#[no_mangle]
pub unsafe extern "C" fn srl_profile_save(
    path: Bytes,
    identity: Bytes,
    blob: Bytes,
    has_id: u32,
    profile_id: u32,
    replace: u32,
    detail: *mut ErrorDetail,
) -> i32 {
    boundary(detail, || {
        let path = path.path()?;
        let id = optional_id(has_id, profile_id)?;
        let replace = flag(replace)?;
        let serial = archive_serial(identity.text()?)?;
        let blob = blob.read()?;
        if blob.len() > profile::MAX_BLOB_BYTES {
            return Err(Failure::Invalid(
                "Expected nonempty bounded calibration data".into(),
            ));
        }
        let archive = Archive::new(serial.to_owned(), blob.to_vec(), id)?;
        profile_file::save_archive(path, &archive.encode(), replace).map_err(Failure::Io)
    })
}

#[no_mangle]
pub extern "C" fn srl_profile_startup(device_id: u32, local_id: u32) -> u32 {
    match profile::startup_action(device_id, local_id) {
        StartupAction::Unchanged => 0,
        StartupAction::Apply => 1,
        StartupAction::StartStop => 2,
    }
}

/// Determine whether a stop requires the supplied archive to be applied.
/// # Safety
/// Input spans, aligned apply and error outputs must cover separate valid regions.
#[no_mangle]
pub unsafe extern "C" fn srl_profile_stop(
    has_device_id: u32,
    device_id: u32,
    local_id: u32,
    archive_identity: Bytes,
    has_archive_id: u32,
    archive_id: u32,
    actual_identity: Bytes,
    apply: *mut u32,
    detail: *mut ErrorDetail,
) -> i32 {
    boundary(detail, || {
        if apply.is_null() || !apply.is_aligned() {
            return Err(Failure::Argument);
        }
        let restore = profile::stop_restore(
            optional_id(has_device_id, device_id)?,
            local_id,
            archive_identity.optional_text()?,
            optional_id(has_archive_id, archive_id)?,
            actual_identity.optional_text()?,
        )?;
        ptr::write(apply, u32::from(restore));
        Ok(())
    })
}
