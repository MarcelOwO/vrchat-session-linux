//! Local SDK endpoints for one established eye device generation.
use super::{CalibrationApi, GenerationReport};
use crate::{
    eye_calibration::Owner,
    eye_parameters::{timesync::ClockServer, Server},
    eye_startup::StartupCalibrationStatus,
    eye_stream::{
        driver::{DriverError, EyeDriver, Turn},
        Dispatch,
    },
    Result,
};
use sranipal_core::wire::{broker::Broker, Mode};
use sranipal_usb::{sys::Kernel, Device};
use std::path::Path;

pub(super) struct Controls {
    parameters: Server,
    clock: ClockServer,
    calibration: Option<Owner>,
}

impl Controls {
    pub(super) fn bind(
        root: &Path,
        policy: &CalibrationApi,
        serial: Option<&str>,
        version: Option<u32>,
        timeout: f64,
        startup: &StartupCalibrationStatus,
    ) -> Result<Self> {
        Ok(Self {
            parameters: Server::bind(root)?,
            clock: ClockServer::bind(root)?,
            calibration: policy.open(root, serial, version, timeout, startup)?,
        })
    }

    pub(super) fn service(&mut self, driver: &mut EyeDriver) -> Result<()> {
        driver.service_parameters(&mut self.parameters)?;
        self.clock.service()?;
        if let Some(owner) = &mut self.calibration {
            owner.server.service(&mut owner.device)?;
        }
        Ok(())
    }

    pub(super) fn step<K: Kernel>(
        &mut self,
        driver: &mut EyeDriver,
        transport: &mut Device<K>,
        broker: &mut Broker,
        now_ns: &mut impl FnMut() -> Result<u64>,
        end: u64,
        mode: Mode,
    ) -> std::result::Result<Turn, DriverError> {
        let Some(owner) = &mut self.calibration else {
            return driver.step(transport, now_ns, end, Some(&mut self.clock));
        };
        let now = now_ns()?;
        if now < end {
            owner
                .device
                .advance(transport, broker, mode, now as f64 / 1e9, end as f64 / 1e9)?;
        }
        driver.step_with_timed_dispatch(
            transport,
            now_ns,
            end,
            Some(&mut self.clock),
            |packet, stamp| {
                owner
                    .device
                    .packet(broker, mode, packet, stamp as f64 / 1e9)?;
                Ok(Dispatch::Continue)
            },
        )
    }

    pub(super) fn snapshot(&self, report: &mut GenerationReport) {
        report.calibration_session_unresolved = self
            .calibration
            .as_ref()
            .is_some_and(|owner| owner.device.unresolved());
    }

    pub(super) fn retire(
        &mut self,
        driver: &mut EyeDriver,
        broker: &mut Broker,
        report: &mut GenerationReport,
    ) {
        driver.retire_clock_request(&mut self.clock);
        report.calibration_session_unresolved = self
            .calibration
            .as_mut()
            .is_some_and(|owner| owner.device.retire(broker));
    }
}
