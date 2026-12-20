use super::*;
use crate::eye_parameters::{PredictorCommand, Request, Server};
use std::io;
use std::sync::{Arc, Mutex};

/// The supervisor holds the model for its lifetime. Each device generation
/// borrows it exclusively, recreating its USB, camera and stereo buffers.
#[derive(Clone)]
pub(crate) struct LiveEyeModel(Arc<Mutex<Option<EyeProcessor>>>);

impl LiveEyeModel {
    pub(crate) fn load(assets: &Path) -> Result<Self> {
        Ok(Self(Arc::new(Mutex::new(Some(EyeProcessor::load(
            assets,
        )?)))))
    }

    pub(crate) fn take(&self) -> Result<EyeFramePipeline> {
        let processor = self
            .0
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take()
            .ok_or(Error::Invalid(
                "eye predictor already belongs to an active connection",
            ))?;
        Ok(EyeFramePipeline {
            association: Association::HtcBuffer,
            processor: Some(processor),
            bypass: EyeBypass::default(),
            live: Some(self.clone()),
            camera: Default::default(),
        })
    }
}

impl Drop for EyeFramePipeline {
    fn drop(&mut self) {
        if let Some(live) = &self.live {
            *live.0.lock().unwrap_or_else(|e| e.into_inner()) = self.processor.take();
        }
    }
}

/// The prediction histories belong to the pipeline. USB framing, image
/// association and the clock estimator belong to a single connection.
pub struct EyeFramePipeline {
    pub(super) association: Association,
    processor: Option<EyeProcessor>,
    pub(super) bypass: EyeBypass,
    live: Option<LiveEyeModel>,
    pub(crate) camera: eye_processing::SharedCamera,
}

impl EyeFramePipeline {
    pub fn load(
        association: Association,
        assets: Option<&Path>,
        bypass: EyeBypass,
    ) -> Result<Self> {
        let processor = match association {
            Association::WearableOnly if bypass.legacy || bypass.v2 => {
                return Err(Error::Invalid(
                    "predictor bypass requires image association",
                ));
            }
            Association::WearableOnly => None,
            _ => Some(EyeProcessor::load(assets.ok_or(Error::Invalid(
                "model assets are required for eye images",
            ))?)?),
        };
        Ok(Self {
            association,
            processor,
            bypass,
            live: None,
            camera: Default::default(),
        })
    }

    /// Service camera and predictor controls between frames on their owning thread.
    pub fn service_parameters(
        &mut self,
        server: &mut Server,
        gaze: &mut CameraGaze,
        events: &EyeEvents,
        output: &mut EyePublisher,
    ) -> io::Result<()> {
        server.service(|request| {
            let camera = || self.camera.lock().unwrap_or_else(|e| e.into_inner());
            match request {
                Request::HostedCamera(state) => {
                    camera()
                        .configure(state, || output.clear_hosted_camera())
                        .map_err(|_| 13)?;
                    return Ok(state.acknowledgement());
                }
                Request::HostedCameraGet => return camera().sensitivity(),
                Request::HostedCameraSet(value) => return camera().set(value),
                Request::RestoreHostedCamera { value, explicit } => {
                    return camera().restore(value, explicit)
                }
                _ => {}
            }
            if let Request::Hosted(version, state) = request {
                let model = self.processor.as_mut().ok_or(13)?;
                let now = crate::monotonic_ns().map_err(|_| 13)?;
                model
                    .configure_hosted(version, state, |update| match update {
                        eye_processing::ModuleUpdate::Keep => Ok(()),
                        eye_processing::ModuleUpdate::Clear => {
                            output.set_hosted_prediction(version, None, now)
                        }
                        eye_processing::ModuleUpdate::Publish(prediction) => {
                            output.set_hosted_prediction(version, Some(&prediction), now)
                        }
                    })
                    .map_err(|_| 13)?;
                return Ok(state.acknowledgement());
            }
            let Request::Predictor(version, command) = request else {
                return gaze.parameter(request, events);
            };
            let model = self.processor.as_mut().ok_or(13)?;
            match command {
                PredictorCommand::SetBypass(enabled) => {
                    output.check_hosted_prediction().map_err(|_| 13)?;
                    model.set_hosted_bypass(version, enabled);
                    Ok(f64::from(enabled))
                }
                PredictorCommand::Reset => {
                    model.reset_hosted_predictor(version);
                    Ok(0.0)
                }
                PredictorCommand::Reinitialize => {
                    model.reinitialize_hosted_predictor(version);
                    Ok(0.0)
                }
            }
        })
    }

    pub fn process(&mut self, sample: &Associated) -> Result<EyeOutput> {
        self.process_original(sample, &sample.verbose, crate::monotonic_ns()?)
    }

    pub fn process_with_gaze(
        &mut self,
        sample: &mut Associated,
        gaze: &mut CameraGaze,
        now_ns: u64,
    ) -> Result<EyeOutput> {
        let original = sample.verbose;
        gaze.filter(sample, now_ns)?;
        self.process_original(sample, &original, now_ns)
    }

    fn process_original(
        &mut self,
        sample: &Associated,
        original: &[u8; sranipal_core::gaze::VERBOSE_BYTES],
        now_ns: u64,
    ) -> Result<EyeOutput> {
        let (managed, camera) = {
            let mut module = self.camera.lock().unwrap_or_else(|e| e.into_inner());
            (
                module.managed(),
                module.feed(sample, original, now_ns, self.processor.is_some())?,
            )
        };
        // Earlier hosts only arrange the predictors. They continue to receive
        // the continuous camera projection until a camera lifecycle is sent.
        let module_verbose = if managed {
            camera.as_ref().map(|frame| &frame.verbose)
        } else {
            Some(&sample.verbose)
        };
        let mut frame = if let Some(model) = self.processor.as_mut() {
            model.process_associated(sample, self.bypass, module_verbose)?
        } else {
            eye_processing::wearable(&sample.verbose, sample.sequence, sample.timestamp)?
        };
        frame.module_camera = camera;
        Ok(frame)
    }

    pub fn model_runs(&self) -> u64 {
        self.processor.as_ref().map_or(0, EyeProcessor::model_runs)
    }

    pub fn cache_hits(&self) -> u64 {
        self.processor.as_ref().map_or(0, EyeProcessor::cache_hits)
    }
}

#[cfg(test)]
mod tests;
