//! Predictor modules fed only by their running, linked camera. A real Start can
//! consume an older retained camera input without any new USB measurement.
use super::{bypassed, step, EyePostprocessor, Version, VERBOSE_BYTES};
use crate::{eye_parameters::HostedState, module_registry::ModuleState};
use std::{collections::VecDeque, sync::Arc};

/// One module publication. Camera fields refer to the source that this
/// predictor consumed, which can precede the current continuous camera frame.
#[derive(Clone, Debug)]
pub struct HostedPrediction {
    pub version: Version,
    pub generation: u64,
    pub sequence: i32,
    pub timestamp: i32,
    pub verbose: [u8; VERBOSE_BYTES],
    pub image: Arc<[u8]>,
    pub values: [f32; 30],
    pub mode: Option<bool>,
}

pub(crate) enum ModuleUpdate {
    Keep,
    Clear,
    Publish(Box<HostedPrediction>),
}

struct CameraInput {
    sequence: i32,
    timestamp: i32,
    verbose: [u8; VERBOSE_BYTES],
    image: Arc<[u8]>,
    raw: [f32; 5],
}

#[derive(Clone)]
struct Branch {
    configuration: HostedState,
    numerical: EyePostprocessor,
    values: [f32; 30],
    mode: Option<bool>,
    inputs: VecDeque<Arc<CameraInput>>,
}

impl Branch {
    fn new(configuration: HostedState) -> Self {
        Self {
            configuration,
            numerical: EyePostprocessor::new(),
            values: [0.; 30],
            mode: None,
            inputs: VecDeque::with_capacity(2),
        }
    }

    fn accepts_input(&self) -> bool {
        self.configuration.camera_running && self.configuration.linked
    }

    fn needs_raw(&self) -> bool {
        (self.configuration.state == Some(ModuleState::Running) && self.mode != Some(true))
            || (self.configuration.linked && self.configuration.state != Some(ModuleState::Created))
    }

    fn consume(&mut self, version: Version) -> Option<HostedPrediction> {
        let camera = self.inputs.front()?;
        let values = if self.mode == Some(true) {
            bypassed(self.values, &camera.verbose)
        } else {
            let origins = [
                camera.verbose[0] & 1 != 0,
                camera.verbose[super::SECOND_EYE_OFFSET] & 1 != 0,
            ];
            // A failed numerical turn must leave both history and queued input
            // in place. Other predictor modules can still consume this sample.
            let mut numerical = self.numerical.clone();
            let processed = step(&mut numerical, version, Some(&camera.raw), origins).ok()?;
            self.numerical = numerical;
            processed
        };
        let frame = HostedPrediction {
            version,
            generation: self.configuration.generation,
            sequence: camera.sequence,
            timestamp: camera.timestamp,
            verbose: camera.verbose,
            image: camera.image.clone(),
            values,
            mode: self.mode,
        };
        self.values = values;
        self.inputs.pop_front();
        Some(frame)
    }
}

#[derive(Default, Clone)]
pub(super) struct ManagedPredictors {
    branches: [Option<Branch>; 2],
}

impl ManagedPredictors {
    fn branch(&mut self, version: Version) -> &mut Option<Branch> {
        &mut self.branches[usize::from(version == Version::V2)]
    }

    pub(super) fn set_bypass(&mut self, version: Version, enabled: bool) -> bool {
        let Some(branch) = self.branch(version) else {
            return false;
        };
        branch.mode = Some(enabled);
        true
    }

    pub(super) fn configure(&mut self, version: Version, next: HostedState) -> ModuleUpdate {
        let slot = self.branch(version);
        let Some(state) = next.state else {
            *slot = None;
            return ModuleUpdate::Clear;
        };
        let replaced = slot
            .as_ref()
            .is_none_or(|b| b.configuration.generation != next.generation);
        if replaced {
            *slot = Some(Branch::new(HostedState {
                state: Some(ModuleState::Created),
                ..next
            }));
        }
        let branch = slot.as_mut().unwrap();
        let prior = branch.configuration.state;
        branch.configuration = next;
        if prior == Some(state) {
            return if replaced {
                ModuleUpdate::Clear
            } else {
                ModuleUpdate::Keep
            };
        }
        match state {
            ModuleState::Initialized => {
                branch.numerical = EyePostprocessor::new();
                branch.values = [0.; 30];
                ModuleUpdate::Clear
            }
            ModuleState::Released => ModuleUpdate::Clear,
            ModuleState::Running => {
                // When a new producer attaches directly into Running, the
                // branch's initial numerical state already represents Initialize.
                if prior == Some(ModuleState::Released) {
                    branch.numerical = EyePostprocessor::new();
                    branch.values = [0.; 30];
                }
                match branch.consume(version) {
                    Some(frame) => ModuleUpdate::Publish(Box::new(frame)),
                    None if replaced => ModuleUpdate::Clear,
                    None => ModuleUpdate::Keep,
                }
            }
            _ if replaced => ModuleUpdate::Clear,
            _ => ModuleUpdate::Keep,
        }
    }

    pub(super) fn needs_raw(&self) -> bool {
        self.branches.iter().flatten().any(Branch::needs_raw)
    }

    pub(super) fn feed(
        &mut self,
        verbose: &[u8; VERBOSE_BYTES],
        sequence: i32,
        timestamp: i32,
        retain_image: impl FnOnce() -> Arc<[u8]>,
        raw: Option<[f32; 5]>,
    ) -> [Option<HostedPrediction>; 2] {
        let mut outputs = [None, None];
        let Some(raw) = raw else { return outputs };
        if !self.branches.iter().flatten().any(Branch::accepts_input) {
            return outputs;
        }
        let input = Arc::new(CameraInput {
            sequence,
            timestamp,
            verbose: *verbose,
            image: retain_image(),
            raw,
        });
        for (i, version) in [Version::V1, Version::V2].into_iter().enumerate() {
            let Some(branch) = self.branch(version) else {
                continue;
            };
            if branch.accepts_input() {
                if branch.inputs.len() == 2 {
                    branch.inputs.pop_front();
                }
                branch.inputs.push_back(input.clone());
                if branch.configuration.state == Some(ModuleState::Running) {
                    outputs[i] = branch.consume(version);
                }
            }
        }
        outputs
    }
}

#[cfg(test)]
mod tests;
