use super::{boundary, io_status, overlaps, span, Handles};
use sranipal_runtime::publication::ports::{PortAnnouncement, PortFamily};
use std::{
    ffi::OsStr,
    os::unix::ffi::OsStrExt,
    path::Path,
    slice,
    sync::{Arc, LazyLock, OnceLock},
};

static ANNOUNCEMENTS: LazyLock<Handles<OnceLock<PortAnnouncement>>> = LazyLock::new(Handles::new);

#[no_mangle]
pub extern "C" fn srl_master_announcement_abi_version() -> u32 {
    1
}

/// # Safety
/// dir covers len immutable Linux path bytes. out must be aligned, writable
/// and disjoint from dir. The path is only borrowed during this call.
#[no_mangle]
pub unsafe extern "C" fn srl_master_announcement_open(
    dir: *const u8,
    len: usize,
    family: u32,
    master: u16,
    alive: u16,
    out: *mut u64,
) -> i32 {
    boundary(|| {
        if len == 0
            || len > isize::MAX as usize
            || dir.is_null()
            || out.is_null()
            || !out.is_aligned()
            || overlaps(
                &span(dir as usize, len)?,
                &span(out as usize, size_of::<u64>())?,
            )
        {
            return Err(1);
        }
        let raw = slice::from_raw_parts(dir, len);
        if raw.contains(&0) {
            return Err(1);
        }
        let family = match family {
            1 => PortFamily::Eye,
            2 => PortFamily::Lip,
            _ => return Err(1),
        };
        let directory = Path::new(OsStr::from_bytes(raw));
        // Reserve the handle before replacing the discovery record. If the
        // registry is exhausted, the current host's lease remains discoverable.
        let slot = Arc::new(OnceLock::new());
        let handle = ANNOUNCEMENTS.insert_shared(slot.clone())?;
        match PortAnnouncement::publish(directory, family, master, alive) {
            Ok(record) => {
                // Only this call can fill the freshly allocated cell.
                slot.get_or_init(|| record);
                out.write(handle);
                Ok(())
            }
            Err(error) => {
                ANNOUNCEMENTS.remove(handle)?;
                Err(io_status(error))
            }
        }
    })
}

/// Release the flock while retaining the obsolete discovery record on disk.
#[no_mangle]
pub extern "C" fn srl_master_announcement_close(handle: u64) -> i32 {
    boundary(|| {
        ANNOUNCEMENTS.remove(handle)?;
        Ok(())
    })
}

#[cfg(test)]
mod tests;
