//! SDK-controlled predictor state, independent of the continuous frame reader.
use super::{
    bypassed, step, EyeOutput, EyePostprocessor, Measurement, PredictionHistory, Result, Version,
};
use crate::eye_projection::Prediction;

struct Branch {
    processor: EyePostprocessor,
    values: [f32; 30],
    bypass: bool,
}

impl Branch {
    fn fork(history: &PredictionHistory, version: Version) -> Self {
        // The first setter forks the output already visible to the client.
        let (processor, values) = match version {
            Version::V1 => {
                let mut slots = [0.; 30];
                slots[..6].copy_from_slice(&history.last_legacy);
                (history.legacy.as_ref().unwrap_or(&history.modern), slots)
            }
            Version::V2 => (&history.modern, history.last_modern),
        };
        Self {
            processor: processor.clone(),
            values,
            bypass: false,
        }
    }

    fn process(
        &mut self,
        version: Version,
        measured: &Measurement<'_>,
        raw: Option<&[f32; 5]>,
    ) -> Result<()> {
        self.values = if self.bypass {
            bypassed(self.values, measured.verbose)
        } else {
            let origins = [
                measured.verbose[0] & 1 != 0,
                measured.verbose[super::SECOND_EYE_OFFSET] & 1 != 0,
            ];
            step(&mut self.processor, version, raw, origins)?
        };
        Ok(())
    }
}

#[derive(Default)]
pub(super) struct HostedPredictors {
    legacy: Option<Branch>,
    modern: Option<Branch>,
}

impl HostedPredictors {
    fn branch(&mut self, version: Version) -> &mut Option<Branch> {
        match version {
            Version::V1 => &mut self.legacy,
            Version::V2 => &mut self.modern,
        }
    }
    pub(super) fn set(&mut self, history: &PredictionHistory, version: Version, enabled: bool) {
        self.branch(version)
            .get_or_insert_with(|| Branch::fork(history, version))
            .bypass = enabled;
    }
    pub(super) fn remove(&mut self, version: Version) {
        *self.branch(version) = None;
    }
    pub(super) fn reinitialize(&mut self, version: Version) {
        if let Some(branch) = self.branch(version) {
            branch.processor = EyePostprocessor::new();
            branch.values = [0.; 30];
        }
    }
    pub(super) fn needs_raw(&self) -> bool {
        [&self.legacy, &self.modern]
            .into_iter()
            .flatten()
            .any(|b| !b.bypass)
    }
    pub(super) fn process(
        &mut self,
        measured: &Measurement<'_>,
        raw: Option<&[f32; 5]>,
        continuous: &EyeOutput,
    ) -> Result<Option<Prediction>> {
        if self.legacy.is_none() && self.modern.is_none() {
            return Ok(None);
        }
        let legacy = if let Some(b) = &mut self.legacy {
            b.process(Version::V1, measured, raw)?;
            b.values[..6].try_into().unwrap()
        } else {
            continuous.legacy.expect("stereo legacy prediction")
        };
        let modern = if let Some(b) = &mut self.modern {
            b.process(Version::V2, measured, raw)?;
            b.values
        } else {
            continuous.processed.expect("stereo v2 prediction")
        };
        Ok(Some(Prediction {
            legacy,
            modern,
            modes: [
                self.legacy.as_ref().map(|b| b.bypass),
                self.modern.as_ref().map(|b| b.bypass),
            ],
        }))
    }
}
