//! Profile notifications, generation-bound snapshot storage and Stop-time lookup.
//! The eye owner serializes the corresponding retrieve/apply transactions.
use crate::{eye_device::setting_directory, eye_startup::StartupCalibrationStatus};
use sranipal_core::{
    calibration::{
        profile::{stop_restore, Archive},
        profile_file::{self, FileKind, ReadError},
    },
    control,
    wire::Packet,
};
use std::{
    fs, io,
    os::unix::fs::DirBuilderExt,
    path::{Path, PathBuf},
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Snapshot {
    id: u32,
    generation: u64,
    automatic: bool,
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum StopRestore {
    NoChange(Option<String>),
    Apply(Vec<u8>),
}

pub(crate) struct Profiles {
    serial: String,
    // None selects the explicit no-local-profile policy for automatic work.
    directory: Option<PathBuf>,
    id: Option<u32>,
    generation: u64,
    checked_generation: Option<u64>,
    // A failed automatic retrieve must not cause an older archive to be restored.
    read_error: Option<String>,
}

impl Profiles {
    pub(crate) fn new(
        serial: String,
        directory: Option<&Path>,
        startup: &StartupCalibrationStatus,
    ) -> Self {
        Self {
            serial,
            directory: directory.map(Path::to_owned),
            id: startup.device_profile_id,
            generation: startup.profile_generation,
            checked_generation: startup.startup_profile_generation,
            read_error: None,
        }
    }

    pub(crate) fn observe(&mut self, packet: &Packet) {
        if let [0x4e, _, _, 3220, 0] = packet.message.words {
            if let Ok(decoded) = control::decode_reply(3220, 0, &packet.message.payload) {
                let id =
                    u32::from_le_bytes(decoded.try_into().expect("profile codec returns one word"));
                if self.id != Some(id) {
                    self.id = Some(id);
                    self.generation += 1;
                }
            }
        }
    }

    fn archive_path(&self) -> Result<PathBuf, String> {
        let directory =
            setting_directory(self.directory.clone(), "calibration").map_err(|e| e.to_string())?;
        Ok(profile_file::local_archive_path(&directory, &self.serial))
    }

    fn load(&self) -> Result<Option<Archive>, String> {
        let data = match profile_file::read(&self.archive_path()?, FileKind::Archive) {
            Ok(bytes) => bytes,
            Err(ReadError::Io(err)) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(err) => return Err(err.to_string()),
        };
        let archive = Archive::decode(&data).map_err(|e| e.to_string())?;
        archive
            .check_identity(&self.serial)
            .map_err(|e| e.to_string())?;
        archive.require_bound().map_err(|e| e.to_string())?;
        Ok(Some(archive))
    }

    fn has_new_profile(&self) -> bool {
        self.id.is_some_and(|id| id != 0) && self.checked_generation != Some(self.generation)
    }

    /// Check each newly observed nonzero generation once. The caller only asks
    /// for work while a retrieve can run on the shared calibration transaction.
    pub(crate) fn next_changed(&mut self) -> Option<Snapshot> {
        if self.directory.is_none() || !self.has_new_profile() {
            return None;
        }
        self.checked_generation = Some(self.generation);
        self.read_error = None;
        // An unreadable local archive does not authorize overwriting it. Stop
        // independently looks up the file again after the device acknowledgment.
        let archive = self.load().ok()?;
        let id = self.id?;
        if archive.is_some_and(|a| a.profile_id() == Some(id)) {
            return None;
        }
        Some(Snapshot {
            id,
            generation: self.generation,
            automatic: true,
        })
    }

    pub(crate) fn explicit_snapshot(&self) -> Result<Snapshot, String> {
        let id = self.id.ok_or("No calibration profile ID observed")?;
        Ok(Snapshot {
            id,
            generation: self.generation,
            automatic: false,
        })
    }

    fn save_snapshot(&self, snapshot: Snapshot, blob: Vec<u8>) -> Result<(), String> {
        // A -> B -> A while retrieving is a new profile generation even when
        // its ID matches the original request. Never label stale bytes as A.
        if snapshot.generation != self.generation || self.id != Some(snapshot.id) {
            return Err("Profile ID changed during retrieval".into());
        }
        let archive = Archive::new(self.serial.clone(), blob, Some(snapshot.id))
            .map_err(|e| e.to_string())?;
        let path = self.archive_path()?;
        let parent = path.parent().expect("per-tracker archive has a parent");
        fs::DirBuilder::new()
            .mode(0o700)
            .recursive(true)
            .create(parent)
            .map_err(|e| e.to_string())?;
        profile_file::save_archive(&path, &archive.encode(), true).map_err(|e| e.to_string())
    }

    pub(crate) fn finish_read(
        &mut self,
        snapshot: Snapshot,
        result: Result<Vec<u8>, String>,
    ) -> Result<(), String> {
        let result = result.and_then(|bytes| self.save_snapshot(snapshot, bytes));
        match &result {
            Ok(()) => {
                self.checked_generation = Some(snapshot.generation);
                self.read_error = None;
            }
            Err(err) if snapshot.automatic => self.read_error = Some(err.clone()),
            _ => (),
        }
        result
    }

    fn restore_blob(&self, archive: Archive) -> Result<Option<Vec<u8>>, String> {
        let local = archive
            .profile_id()
            .ok_or("Local calibration archive lacks an observed profile ID")?;
        let apply = stop_restore(
            self.id,
            local,
            Some(archive.device_identity()),
            archive.profile_id(),
            Some(&self.serial),
        )
        .map_err(|e| e.to_string())?;
        Ok(apply.then(|| archive.blob().to_vec()))
    }

    pub(crate) fn explicit_restore(&self) -> Result<Option<Vec<u8>>, String> {
        let archive = self
            .load()?
            .ok_or("No local calibration profile for this tracker")?;
        self.restore_blob(archive)
    }

    /// Resolve the currently saved archive *after* the Stop acknowledgment and
    /// any profile-change retrieve in that USB batch have both been processed.
    pub(crate) fn stop_restore(&self) -> Result<StopRestore, String> {
        if self.directory.is_none() {
            return Ok(StopRestore::NoChange(Some(
                "Explicit no-local-profile policy".into(),
            )));
        }
        if self.id.is_some_and(|id| id != 0) {
            if let Some(error) = &self.read_error {
                return Err(error.clone());
            }
            if self.has_new_profile() {
                return Err("Current tracker profile has not been saved".into());
            }
        }
        match self.load() {
            // The Windows Stop handler completes successfully on local lookup
            // failure. A failed device retrieve, decision or apply is separate.
            Err(error) => Ok(StopRestore::NoChange(Some(format!(
                "Local calibration profile unavailable: {error}"
            )))),
            Ok(None) => Ok(StopRestore::NoChange(None)),
            Ok(Some(archive)) => Ok(match self.restore_blob(archive)? {
                Some(blob) => StopRestore::Apply(blob),
                None => StopRestore::NoChange(None),
            }),
        }
    }
}

#[cfg(test)]
mod tests;
