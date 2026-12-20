//! SDK camera history advances only when its logical module runs. The shared
//! sensitivity factor outlives the camera, while a new camera starts bypassed.
use super::{VERBOSE_BYTES, ZERO_IMAGE};
use crate::{
    eye_events::Associated, eye_parameters::HostedState, module_registry::ModuleState, Error,
    Result,
};
use sranipal_core::gaze::GazeBank;
use std::sync::{Arc, Mutex, OnceLock};

#[derive(Debug, Clone)]
pub struct HostedCamera {
    pub generation: u64,
    pub sequence: i32,
    pub timestamp: i32,
    pub verbose: [u8; VERBOSE_BYTES],
    pub image: Option<Arc<[u8]>>,
}

pub(crate) type SharedCamera = Arc<Mutex<CameraModule>>;

pub(crate) struct CameraModule {
    state: Option<HostedState>,
    bank: Option<GazeBank>,
    factor: f64,
    explicit: bool,
}

impl Default for CameraModule {
    fn default() -> Self {
        Self {
            state: None,
            bank: None,
            factor: crate::eye_stream::gaze::DEFAULT_SENSITIVITY,
            explicit: false,
        }
    }
}

impl CameraModule {
    pub(crate) fn managed(&self) -> bool {
        self.state.is_some()
    }

    pub(crate) fn configure(
        &mut self,
        next: HostedState,
        clear: impl FnOnce() -> Result<()>,
    ) -> Result<()> {
        if self.state == Some(next) {
            return Ok(());
        }
        let replace = self
            .state
            .is_none_or(|old| old.generation != next.generation || old.state.is_none());
        if replace
            || matches!(
                next.state,
                None | Some(ModuleState::Released | ModuleState::Initialized)
            )
        {
            clear()?;
        }
        if next.state.is_none() {
            self.bank = None;
            self.explicit = false;
        } else if replace {
            self.bank = Some(
                GazeBank::new(self.factor)
                    .map_err(|_| Error::Invalid("invalid hosted camera factor"))?,
            );
            self.explicit = false;
        }
        self.state = Some(next);
        Ok(())
    }

    pub(crate) fn sensitivity(&self) -> std::result::Result<f64, i32> {
        self.bank.as_ref().map(|_| self.factor).ok_or(13)
    }

    pub(crate) fn set(&mut self, factor: f64) -> std::result::Result<f64, i32> {
        self.bank
            .as_mut()
            .ok_or(13)?
            .set_sensitivity(factor)
            .map_err(|_| 1)?;
        self.explicit = true;
        self.factor = factor;
        Ok(factor)
    }

    pub(crate) fn restore(&mut self, value: f64, explicit: bool) -> std::result::Result<f64, i32> {
        let previous = self.sensitivity()?;
        if previous.to_bits() == value.to_bits() && self.explicit == explicit {
            return Ok(0.);
        }
        if explicit {
            self.set(value)?;
        } else {
            self.bank = Some(GazeBank::new(value).map_err(|_| 1)?);
            self.explicit = false;
            self.factor = value;
        }
        Ok(1.)
    }

    pub(crate) fn feed(
        &mut self,
        sample: &Associated,
        original: &[u8; VERBOSE_BYTES],
        now_ns: u64,
        stereo: bool,
    ) -> Result<Option<HostedCamera>> {
        let Some(state) = self
            .state
            .filter(|state| state.state == Some(ModuleState::Running))
        else {
            return Ok(None);
        };
        let bank = self
            .bank
            .as_mut()
            .expect("a running camera owns its filter");
        let verbose = bank
            .apply(original, crate::eye_stream::gaze::gaze_time(now_ns))
            .map_err(|_| Error::Invalid("invalid hosted eye gaze measurement or timestamp"))?;
        static EMPTY_STEREO: OnceLock<Arc<[u8]>> = OnceLock::new();
        let image = stereo.then(|| {
            sample.pixels.clone().unwrap_or_else(|| {
                EMPTY_STEREO
                    .get_or_init(|| Arc::from(ZERO_IMAGE.as_slice()))
                    .clone()
            })
        });
        Ok(Some(HostedCamera {
            generation: state.generation,
            sequence: sample.sequence,
            timestamp: sample.timestamp,
            verbose,
            image,
        }))
    }
}
