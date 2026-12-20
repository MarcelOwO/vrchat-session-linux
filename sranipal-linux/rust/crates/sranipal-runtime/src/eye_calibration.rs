//! Device-side SDK calibration on the established eye USB connection.
pub(crate) mod device;
pub(crate) mod profile;
pub(crate) mod server;

use crate::{eye_startup::StartupCalibrationStatus, Error, Result};
use device::Device;
use profile::Profiles;
use server::Server;
use std::path::{Path, PathBuf};

#[derive(Clone, Default)]
pub enum CalibrationApi {
    #[default]
    Off,
    /// Persist and restore tracker profiles by the negotiated device serial.
    Local(PathBuf),
    /// An SDK Stop finishes without a local profile lookup or restore.
    NoLocalProfile,
}

pub(crate) struct Owner {
    pub device: Device,
    pub server: Server,
}

impl CalibrationApi {
    pub(crate) fn open(
        &self,
        root: &Path,
        serial: Option<&str>,
        version: Option<u32>,
        timeout: f64,
        startup: &StartupCalibrationStatus,
    ) -> Result<Option<Owner>> {
        let directory = match self {
            Self::Off => return Ok(None),
            Self::Local(dir) => Some(dir.as_path()),
            Self::NoLocalProfile => None,
        };
        let serial = serial
            .filter(|s| !s.is_empty())
            .ok_or(Error::Invalid("missing calibration tracker serial"))?;
        let version = version.ok_or(Error::Invalid("missing calibration protocol version"))?;
        let profiles = Profiles::new(serial.to_owned(), directory, startup);
        let device = Device::new(
            version,
            timeout,
            profiles,
            startup.device_calibration_active,
        )?;
        let server = Server::bind(root)?;
        Ok(Some(Owner { device, server }))
    }
}
