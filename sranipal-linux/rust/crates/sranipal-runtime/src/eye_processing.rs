//! Compose synchronized measurements and packed stereo images into eye.frame payloads.
//! Sequence, timestamp and per-eye origin validity come from the measurement source.
mod camera;
mod hosted;
mod managed;
use crate::{read_bounded, Error, Result};
pub use camera::HostedCamera;
pub(crate) use camera::SharedCamera;
use hosted::HostedPredictors;
pub use managed::HostedPrediction;
use managed::ManagedPredictors;
pub(crate) use managed::ModuleUpdate;
use sranipal_core::{
    eye::{EyePostprocessor, Version},
    eye_sdk::{self, FRAME_BYTES},
    gaze::VERBOSE_BYTES,
    model::{Kind, Model, MAX_GRAPH_BYTES, MAX_PARAMETER_BYTES},
};
use std::{path::Path, sync::Arc};

pub const IMAGE_BYTES: usize = 100 * 200;
pub const IMAGE_PAYLOAD_BYTES: usize = FRAME_BYTES + VERBOSE_BYTES + 6 * 4 + IMAGE_BYTES + 30 * 4;
const ZERO_IMAGE: &[u8; IMAGE_BYTES] = &[0; IMAGE_BYTES];
const SDK_VERBOSE_OFFSET: usize = 16;
const SECOND_EYE_OFFSET: usize = 48;
const OPENNESS_OFFSET: usize = 36;

#[derive(Debug, Default, Clone, Copy)]
pub struct EyeBypass {
    pub legacy: bool,
    pub v2: bool,
}

#[derive(Debug)]
pub struct EyeOutput {
    /// Final SDK v2 record followed by the measurement and available predictor data.
    payload: Vec<u8>,
    pub(crate) hosted: Option<crate::eye_projection::Prediction>,
    pub module_predictions: [Option<HostedPrediction>; 2],
    pub module_camera: Option<HostedCamera>,
    pub raw: Option<[f32; 5]>,
    pub legacy: Option<[f32; 6]>,
    pub processed: Option<[f32; 30]>,
}

impl EyeOutput {
    pub fn payload(&self) -> &[u8] {
        &self.payload
    }
}

struct Measurement<'a> {
    verbose: &'a [u8; VERBOSE_BYTES],
    sequence: i32,
    timestamp: i32,
    frame: [u8; FRAME_BYTES],
}
impl<'a> Measurement<'a> {
    fn new(verbose: &'a [u8; VERBOSE_BYTES], sequence: i32, timestamp: i32) -> Result<Self> {
        let mut frame = [0; FRAME_BYTES];
        frame[4..8].copy_from_slice(&sequence.to_le_bytes());
        frame[8..12].copy_from_slice(&timestamp.to_le_bytes());
        frame[SDK_VERBOSE_OFFSET..SDK_VERBOSE_OFFSET + VERBOSE_BYTES].copy_from_slice(verbose);
        eye_sdk::validate_frame(&frame)
            .map_err(|_| Error::Invalid("invalid measured SDK eye frame"))?;
        Ok(Self {
            verbose,
            sequence,
            timestamp,
            frame,
        })
    }
}

/// Publish tracker-provided gaze, pupils and openness without loading an image model.
pub fn wearable(verbose: &[u8; VERBOSE_BYTES], sequence: i32, timestamp: i32) -> Result<EyeOutput> {
    let measured = Measurement::new(verbose, sequence, timestamp)?;
    let mut payload = Vec::with_capacity(FRAME_BYTES + VERBOSE_BYTES);
    payload.extend_from_slice(&measured.frame);
    payload.extend_from_slice(verbose);
    Ok(EyeOutput {
        payload,
        hosted: None,
        module_predictions: [None, None],
        module_camera: None,
        raw: None,
        legacy: None,
        processed: None,
    })
}

#[derive(Clone)]
struct PredictionHistory {
    modern: EyePostprocessor,
    // V1 follows the first six v2 outputs until either predictor first bypasses.
    legacy: Option<EyePostprocessor>,
    last_modern: [f32; 30],
    last_legacy: [f32; 6],
}
impl Default for PredictionHistory {
    fn default() -> Self {
        Self {
            modern: EyePostprocessor::new(),
            legacy: None,
            last_modern: [0.; 30],
            last_legacy: [0.; 6],
        }
    }
}

fn bypassed<const N: usize>(mut previous: [f32; N], verbose: &[u8; VERBOSE_BYTES]) -> [f32; N] {
    // The producer writes slots 1 and 2 in bypass, while the SDK mapper reads
    // slots 2 and 3 for eyelids. Preserve this behavior in both payloads.
    previous[0] = 0.;
    for (slot, offset) in [
        (1, OPENNESS_OFFSET),
        (2, SECOND_EYE_OFFSET + OPENNESS_OFFSET),
    ] {
        previous[slot] = f32::from_le_bytes(verbose[offset..offset + 4].try_into().unwrap());
    }
    previous
}

fn step(
    postprocessor: &mut EyePostprocessor,
    version: Version,
    raw: Option<&[f32; 5]>,
    origins: [bool; 2],
) -> Result<[f32; 30]> {
    postprocessor
        .step(
            version,
            raw.ok_or(Error::Invalid("missing raw eye prediction"))?,
            origins,
        )
        .map_err(|_| Error::Invalid("invalid raw eye prediction"))
}

impl PredictionHistory {
    fn process(
        &mut self,
        measurement: &Measurement<'_>,
        raw: Option<[f32; 5]>,
        image: &[u8],
        bypass: EyeBypass,
    ) -> Result<EyeOutput> {
        let verbose = measurement.verbose;
        let origins = [verbose[0] & 1 != 0, verbose[SECOND_EYE_OFFSET] & 1 != 0];
        // Work on a snapshot. A rejected projection must leave the next sample's
        // two independent histories at their last successful positions.
        let mut next = self.clone();
        if (bypass.legacy || bypass.v2) && next.legacy.is_none() {
            next.legacy = Some(next.modern.clone());
        }
        let processed = if bypass.v2 {
            bypassed(next.last_modern, verbose)
        } else {
            next.last_modern = step(&mut next.modern, Version::V2, raw.as_ref(), origins)?;
            next.last_modern
        };
        let projected = eye_sdk::project_expressions(
            &measurement.frame,
            measurement.sequence,
            measurement.timestamp,
            origins[0],
            origins[1],
            &processed,
        )
        .map_err(|_| Error::Invalid("invalid SDK eye projection"))?;

        let legacy = if bypass.legacy {
            bypassed(next.last_legacy, verbose)
        } else if let Some(history) = &mut next.legacy {
            step(history, Version::V1, raw.as_ref(), origins)?[..6]
                .try_into()
                .unwrap()
        } else {
            processed[..6].try_into().unwrap()
        };
        if legacy.iter().any(|v| !v.is_finite()) {
            return Err(Error::Invalid("nonfinite legacy eye prediction"));
        }
        next.last_legacy = legacy;
        let mut payload = Vec::with_capacity(IMAGE_PAYLOAD_BYTES);
        payload.extend_from_slice(&projected);
        payload.extend_from_slice(verbose);
        for value in legacy {
            payload.extend(value.to_le_bytes());
        }
        payload.extend_from_slice(image);
        for value in processed {
            payload.extend(value.to_le_bytes());
        }
        *self = next;
        Ok(EyeOutput {
            payload,
            hosted: None,
            module_predictions: [None, None],
            module_camera: None,
            raw,
            legacy: Some(legacy),
            processed: Some(processed),
        })
    }
}

pub struct EyeProcessor {
    model: Model,
    history: PredictionHistory,
    hosted: HostedPredictors,
    managed: ManagedPredictors,
    cached_pixels: Vec<u8>,
    cached_raw: Option<[f32; 5]>,
    model_runs: u64,
    cache_hits: u64,
}

impl EyeProcessor {
    pub fn load(assets: &Path) -> Result<Self> {
        let root = assets.join("model/EyePrediction");
        let graph = read_bounded(&root.join("00-0000.params_opencl.json"), MAX_GRAPH_BYTES)?;
        let parameters = read_bounded(
            &root.join("00-0000.params_opencl.params"),
            MAX_PARAMETER_BYTES,
        )?;
        Self::from_assets(&graph, &parameters)
    }

    /// Load the same validated eye model when a caller already owns the bytes.
    pub fn from_assets(graph: &[u8], parameters: &[u8]) -> Result<Self> {
        Ok(Self {
            model: Model::load(Kind::Eye, graph, parameters)?,
            history: PredictionHistory::default(),
            hosted: HostedPredictors::default(),
            managed: ManagedPredictors::default(),
            cached_pixels: Vec::with_capacity(IMAGE_BYTES),
            cached_raw: None,
            model_runs: 0,
            cache_hits: 0,
        })
    }

    pub fn set_hosted_bypass(&mut self, version: Version, enabled: bool) {
        if !self.managed.set_bypass(version, enabled) {
            self.hosted.set(&self.history, version, enabled);
        }
    }

    pub(crate) fn configure_hosted(
        &mut self,
        version: Version,
        configuration: crate::eye_parameters::HostedState,
        publish: impl FnOnce(ModuleUpdate) -> Result<()>,
    ) -> Result<()> {
        // A failed publication can be retried without losing the pending Start
        // input or accidentally acknowledging a state invisible to the reader.
        let mut next = self.managed.clone();
        let update = next.configure(version, configuration);
        publish(update)?;
        self.managed = next;
        self.hosted.remove(version);
        Ok(())
    }

    pub fn reset_hosted_predictor(&mut self, version: Version) {
        self.hosted.remove(version);
    }

    pub fn reinitialize_hosted_predictor(&mut self, version: Version) {
        self.hosted.reinitialize(version);
    }

    pub fn model_runs(&self) -> u64 {
        self.model_runs
    }
    pub fn cache_hits(&self) -> u64 {
        self.cache_hits
    }

    pub fn modern_state(&self) -> &[u8; sranipal_core::eye::STATE_BYTES] {
        self.history.modern.state()
    }

    /// Evaluate a hosted input using this processor's image cache without
    /// committing to either continuous prediction history.
    pub fn infer_image(&mut self, image: Option<&[u8]>) -> Result<[f32; 5]> {
        let image = image.unwrap_or(ZERO_IMAGE);
        if image.len() != IMAGE_BYTES {
            return Err(Error::Invalid("expected 20000 stereo eye image bytes"));
        }
        if let Some(raw) = self.cached_raw {
            if self.cached_pixels == image {
                self.cache_hits += 1;
                return Ok(raw);
            }
        }
        self.cached_raw = None;
        self.model_runs += 1;
        let raw = self
            .model
            .image(image)?
            .try_into()
            .map_err(|_| Error::Invalid("eye model returned the wrong output size"))?;
        self.cached_pixels.clear();
        self.cached_pixels.extend_from_slice(image);
        self.cached_raw = Some(raw);
        Ok(raw)
    }

    /// One image prediction feeds both SDK versions. A missing initial image uses
    /// the camera's zero-initialized 100-by-200 stereo buffer. Reused images
    /// reuse the CNN result while every measurement advances active histories.
    pub fn process(
        &mut self,
        verbose: &[u8; VERBOSE_BYTES],
        sequence: i32,
        timestamp: i32,
        image: Option<&[u8]>,
        bypass: EyeBypass,
    ) -> Result<EyeOutput> {
        self.process_with_raw(verbose, sequence, timestamp, image, bypass, false)
    }

    /// Hosted SDK predictors can request the shared raw values even when both
    /// continuous predictors bypass. Their private histories advance elsewhere.
    pub fn process_with_raw(
        &mut self,
        verbose: &[u8; VERBOSE_BYTES],
        sequence: i32,
        timestamp: i32,
        image: Option<&[u8]>,
        bypass: EyeBypass,
        require_raw: bool,
    ) -> Result<EyeOutput> {
        let measured = Measurement::new(verbose, sequence, timestamp)?;
        let image = image.unwrap_or(ZERO_IMAGE);
        self.process_measurement(measured, image, bypass, require_raw, Some(verbose), || {
            Arc::from(image)
        })
    }

    /// Keep the immutable image already owned by the stereo assembler when a
    /// linked SDK module queues this input, including when both modules need it.
    pub(crate) fn process_associated(
        &mut self,
        sample: &crate::eye_events::Associated,
        bypass: EyeBypass,
        module_verbose: Option<&[u8; VERBOSE_BYTES]>,
    ) -> Result<EyeOutput> {
        let measured = Measurement::new(&sample.verbose, sample.sequence, sample.timestamp)?;
        let image = sample.pixels.as_deref().unwrap_or(ZERO_IMAGE);
        self.process_measurement(measured, image, bypass, false, module_verbose, || {
            sample.pixels.clone().unwrap_or_else(|| Arc::from(image))
        })
    }

    fn process_measurement(
        &mut self,
        measured: Measurement<'_>,
        image: &[u8],
        bypass: EyeBypass,
        require_raw: bool,
        module_verbose: Option<&[u8; VERBOSE_BYTES]>,
        retain_image: impl FnOnce() -> Arc<[u8]>,
    ) -> Result<EyeOutput> {
        if image.len() != IMAGE_BYTES {
            return Err(Error::Invalid("expected 20000 stereo eye image bytes"));
        }
        let raw = if bypass.v2
            && bypass.legacy
            && !require_raw
            && !self.hosted.needs_raw()
            && !self.managed.needs_raw()
        {
            None
        } else {
            Some(self.infer_image(Some(image))?)
        };
        let mut frame = self.history.process(&measured, raw, image, bypass)?;
        frame.hosted = self.hosted.process(&measured, raw.as_ref(), &frame)?;
        if let Some(verbose) = module_verbose {
            frame.module_predictions = self.managed.feed(
                verbose,
                measured.sequence,
                measured.timestamp,
                retain_image,
                raw,
            );
        }
        Ok(frame)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use sha2::{Digest, Sha256};

    fn verbose(i: i32) -> [u8; VERBOSE_BYTES] {
        let mut v = [0; VERBOSE_BYTES];
        v[0] = 4 + u8::from(i % 3 != 0);
        v[48] = 8 + u8::from(i % 5 != 0);
        v[36..40].copy_from_slice(&(f32::from((i % 4) as u8) / 4.).to_le_bytes());
        v[84..88].copy_from_slice(&(f32::from((i % 8) as u8) / 8.).to_le_bytes());
        v[198] = 0xa5; // tail padding belongs to the measured record
        v
    }

    #[test]
    fn wearable_preserves_abi_bytes_and_rejects_invalid_measurements() {
        let v = verbose(7);
        let out = wearable(&v, i32::MIN, i32::MAX).unwrap();
        let mut expected = vec![0; 440];
        expected[4..8].copy_from_slice(&i32::MIN.to_le_bytes());
        expected[8..12].copy_from_slice(&i32::MAX.to_le_bytes());
        expected[16..216].copy_from_slice(&v);
        expected[240..].copy_from_slice(&v);
        assert_eq!(out.payload(), expected);
        assert!(out.raw.is_none() && out.legacy.is_none() && out.processed.is_none());
        let mut invalid = v;
        invalid[144] = 2; // convergence validity
        assert!(wearable(&invalid, 0, 0).is_err());
    }

    #[test]
    fn payloads_match_python_across_warmup_independent_bypasses_and_resumption() {
        // Complete outputs of EyeRuntime._publish_with_image in the Python reference
        // using these exact five raw inputs and 160 measurement callbacks. Exercise
        // normal shared history, v1 bypass, both bypassed, v2 bypass and resumption.
        let mut digest = Sha256::new();
        let mut history = PredictionHistory::default();
        for i in 0..160 {
            let v = verbose(i);
            let measured = Measurement::new(&v, i - 100, 1001 - i).unwrap();
            let raw = [
                1.,
                if i % 7 < 5 { 0.375 } else { 0.625 },
                if i % 11 < 7 { 0.25 } else { 0.875 },
                0.25,
                0.5,
            ];
            let bypass = EyeBypass {
                legacy: (80..110).contains(&i),
                v2: (100..135).contains(&i),
            };
            let raw = (!(bypass.legacy && bypass.v2)).then_some(raw);
            let output = history.process(&measured, raw, ZERO_IMAGE, bypass).unwrap();
            assert_eq!(output.payload().len(), 20584);
            assert_eq!(output.raw, raw);
            digest.update(output.payload());
        }
        assert_eq!(
            format!("{:x}", digest.finalize()),
            "910b9b66d1bf8fa19c23c779b566c7e0d6db210a31fd40ce4ebf9b657604085b"
        );
    }

    #[test]
    fn projection_failure_does_not_commit_either_history_or_last_output() {
        let v = verbose(3);
        let mut measured = Measurement::new(&v, 7, 19).unwrap();
        let mut history = PredictionHistory::default();
        let raw = Some([1., 0.5, 0.75, 0.25, 0.875]);
        history
            .process(&measured, raw, ZERO_IMAGE, EyeBypass::default())
            .unwrap();
        let prior = history.clone();
        measured.sequence = 8; // simulate a projection rejection after the v2 step
        assert!(history
            .process(
                &measured,
                raw,
                ZERO_IMAGE,
                EyeBypass {
                    legacy: true,
                    v2: false
                }
            )
            .is_err());
        assert_eq!(history.modern.state(), prior.modern.state());
        assert!(history.legacy.is_none());
        assert_eq!(history.last_modern, prior.last_modern);
        assert_eq!(history.last_legacy, prior.last_legacy);
    }

    #[test]
    #[cfg_attr(
        not(feature = "model-tests"),
        ignore = "requires local SRanipal models"
    )]
    fn private_predictor_can_request_the_model_while_both_continuous_branches_bypass() {
        let root = crate::model_test_assets::root();
        let mut model = EyeProcessor::load(&root).unwrap();
        let bypass = EyeBypass {
            legacy: true,
            v2: true,
        };
        let measured = verbose(3);
        let direct = model.process(&measured, 11, 90, None, bypass).unwrap();
        assert!(direct.raw.is_none());
        model.set_hosted_bypass(Version::V1, false);
        let result = model.process(&measured, 11, 90, None, bypass).unwrap();
        assert_eq!(result.payload(), direct.payload());
        assert!(result.raw.is_some());
        assert_eq!(result.hosted.unwrap().modes, [Some(false), None]);
        assert_eq!(model.model_runs(), 1);
        model.set_hosted_bypass(Version::V1, true);
        let result = model.process(&measured, 11, 90, None, bypass).unwrap();
        assert_eq!(result.payload(), direct.payload());
        assert!(result.raw.is_none());
        assert_eq!(result.hosted.unwrap().modes, [Some(true), None]);
        model.reset_hosted_predictor(Version::V1);
        let result = model.process(&measured, 11, 90, None, bypass).unwrap();
        assert!(result.hosted.is_none());
        assert_eq!((model.model_runs(), model.cache_hits()), (1, 0));
    }

    #[test]
    #[cfg_attr(
        not(feature = "model-tests"),
        ignore = "requires local SRanipal models"
    )]
    fn missing_and_repeated_images_share_only_inference_and_both_bypasses_skip_it() {
        let root = crate::model_test_assets::root();
        let mut processor = EyeProcessor::load(&root).unwrap();
        let v = verbose(1);
        let normal = EyeBypass::default();
        let both = EyeBypass {
            legacy: true,
            v2: true,
        };
        let first = processor.process(&v, 1, -1, None, normal).unwrap();
        assert_eq!(&first.payload()[464..20464], ZERO_IMAGE.as_slice());
        let state = *processor.history.modern.state();
        let repeated = processor
            .process(&v, 2, -2, Some(ZERO_IMAGE), normal)
            .unwrap();
        assert_eq!(repeated.raw, first.raw);
        assert_ne!(processor.history.modern.state(), &state);
        let mut pixels = [0; IMAGE_BYTES];
        pixels[0] = 18;
        pixels[IMAGE_BYTES - 1] = 79;
        let bypassed = processor.process(&v, 3, -3, Some(&pixels), both).unwrap();
        assert_eq!(bypassed.raw, None);
        assert_eq!(&bypassed.payload()[464..20464], &pixels);
        assert_eq!((processor.model_runs(), processor.cache_hits()), (1, 1));

        let mut invalid = v;
        invalid[8..12].copy_from_slice(&f32::NAN.to_le_bytes());
        assert!(processor
            .process(&invalid, 4, 0, Some(&pixels), normal)
            .is_err());
        assert!(processor
            .process(&v, 4, 0, Some(&pixels[..IMAGE_BYTES - 1]), both)
            .is_err());
        assert_eq!((processor.model_runs(), processor.cache_hits()), (1, 1));

        processor.process(&v, 4, 0, None, normal).unwrap();
        let changed = processor
            .process(
                &v,
                5,
                0,
                Some(&pixels),
                EyeBypass {
                    legacy: false,
                    v2: true,
                },
            )
            .unwrap();
        assert!(changed.raw.is_some());
        assert_eq!((processor.model_runs(), processor.cache_hits()), (2, 2));
    }
}
