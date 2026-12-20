//! Per-camera smoothing state shared by the live and replay frame producers.
use crate::{
    eye_events::{Associated, EyeEvents},
    eye_parameters::{Request, Server},
    Error, Result,
};
use sranipal_core::gaze::GazeBank;
use std::io;

pub const DEFAULT_SENSITIVITY: f64 = 0.007;

pub(crate) fn gaze_time(now_ns: u64) -> f64 {
    (now_ns / 1_000_000) as f64 / 1000.
}

pub struct CameraGaze {
    pub(super) bank: GazeBank,
    pub(super) factor: f64,
}

impl CameraGaze {
    /// A newly connected camera retains the host's factor but starts bypassed.
    pub fn new(factor: f64) -> Result<Self> {
        let bank = GazeBank::new(factor)
            .map_err(|_| Error::Invalid("invalid initial gaze sensitivity"))?;
        Ok(Self { bank, factor })
    }

    pub(super) fn set(&mut self, value: f64) -> Result<()> {
        self.bank
            .set_sensitivity(value)
            .map_err(|_| Error::Invalid("gaze sensitivity outside the supported range"))?;
        self.factor = value;
        Ok(())
    }

    pub fn service(&mut self, server: &mut Server, events: &EyeEvents) -> io::Result<()> {
        server.service(|request| self.parameter(request, events))
    }

    pub(super) fn parameter(
        &mut self,
        request: Request,
        events: &EyeEvents,
    ) -> std::result::Result<f64, i32> {
        match request {
            Request::Get => Ok(self.factor),
            Request::Set(value) => {
                self.set(value).map_err(|_| 1)?;
                Ok(self.factor)
            }
            Request::CalibrationNeeded => events
                .is_user_calibration_needed()
                .map(f64::from)
                .map_err(|_| 13),
            Request::Predictor(..)
            | Request::Hosted(..)
            | Request::HostedCamera(..)
            | Request::HostedCameraGet
            | Request::HostedCameraSet(..)
            | Request::RestoreHostedCamera { .. } => Err(13),
        }
    }

    pub fn filter(&mut self, sample: &mut Associated, now_ns: u64) -> Result<()> {
        let timestamp = gaze_time(now_ns);
        sample.verbose = self
            .bank
            .apply(&sample.verbose, timestamp)
            .map_err(|_| Error::Invalid("invalid eye gaze measurement or timestamp"))?;
        Ok(())
    }
}
