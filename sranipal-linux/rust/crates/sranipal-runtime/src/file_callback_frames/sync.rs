//! Synchronous GetMultiData reads from the file-backed SDK producer.
use super::{
    eye_sdk, field_sizes, fresh_at, invalid, Format, Identity, Kernel, Source, System, Version,
    LEGACY_END, VERBOSE_BYTES,
};
use crate::{
    eye_modules::{Bundle, HostedRead},
    master_wire::MAX_FIELDS,
    publication::{announced_camera_images, announced_facial_camera},
};
use std::{io, path::Path, sync::Arc};

fn inputs(kind: i32) -> io::Result<&'static [Format]> {
    match kind {
        // The modern facial producer wins ties in the combined host.
        9 => Ok(&[Format::Lip(Version::V2), Format::Lip(Version::V1)]),
        10 => Ok(&[Format::Lip(Version::V1)]),
        15 => Ok(&[Format::Lip(Version::V2)]),
        11 | 12 | 14 => Ok(&[Format::Eye]),
        _ => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "unknown SDK module",
        )),
    }
}

fn valid_fields(kind: i32, fields: &[u16]) -> bool {
    (1..=MAX_FIELDS).contains(&fields.len())
        && field_sizes(kind)
            .is_some_and(|sizes| fields.iter().all(|&f| usize::from(f) < sizes.len()))
}

fn copy_fields(source: &Source, kind: i32, fields: &[u16]) -> Option<Vec<Vec<u8>>> {
    fields
        .iter()
        .map(|&f| source.field(kind, f).map(<[u8]>::to_vec))
        .collect()
}

/// Native cameras can be ready for SDK initialization before their first frame.
/// File-only adapters report availability through a valid publication.
pub fn family_ready(root: &Path, kind: i32) -> bool {
    inputs(kind).is_ok_and(|formats| {
        let available = || {
            formats.iter().any(|&format| {
                Source::new(root, format)
                    .read(None, false, &|| System.now_ns())
                    .is_ok_and(|identity| identity.is_some())
                    || (format == Format::Eye && announced_camera_images(root).is_some())
            })
        };
        if available() {
            return true;
        }
        // Keep steady-state reads on the frame path. If publication raced the
        // cold-start lookup, the producer has already replaced the frame.
        matches!(kind, 9 | 10 | 15) && (announced_facial_camera(root, kind) || available())
    })
}

/// Identify a measurement-only eye producer without copying any camera image.
/// A base-only SDK file supplies no evidence of wearable-only mode.
pub fn eye_wearable_only(root: &Path) -> Option<bool> {
    let mut source = Source::new(root, Format::Eye);
    source
        .read(None, false, &|| System.now_ns())
        .ok()
        .flatten()
        .map(|_| source.wearable_only())
        .or_else(|| announced_camera_images(root).map(|images| !images))
}

/// A controllable native producer marks each stereo frame with its current generation.
pub(crate) fn eye_hosted_capable(root: &Path) -> bool {
    let mut source = Source::new(root, Format::Eye);
    match source.read(None, false, &|| System.now_ns()) {
        Ok(Some(_)) => source.owner.is_some(),
        _ => announced_camera_images(root) == Some(true),
    }
}

/// Both stereo and wearable native producers can own an SDK camera worker.
pub(crate) fn eye_hosted_camera_capable(root: &Path) -> bool {
    let mut source = Source::new(root, Format::Eye);
    match source.read(None, false, &|| System.now_ns()) {
        Ok(Some(_)) => source.camera_owner.is_some(),
        _ => announced_camera_images(root).is_some(),
    }
}

/// Only an explicit measurement or image layout describes live camera capabilities.
pub(crate) fn eye_image_capability(root: &Path) -> Option<bool> {
    let Some(frame) = Source::new(root, Format::Eye)
        .read(None, false, &|| System.now_ns())
        .ok()
        .flatten()
    else {
        return announced_camera_images(root);
    };
    match frame.size.checked_sub(eye_sdk::FRAME_BYTES)? {
        0 => None,
        VERBOSE_BYTES => Some(false),
        _ => Some(true),
    }
}

/// Fetch fields in caller order, preserving duplicates. All fields must be
/// supplied by the same publication. A valid identifier with unavailable data
/// returns None; an unknown module or field is invalid input.
pub fn read_sdk_fields(root: &Path, kind: i32, fields: &[u16]) -> io::Result<Option<Vec<Vec<u8>>>> {
    if !valid_fields(kind, fields) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid SDK field request",
        ));
    }
    let needs_aux = match kind {
        9 => fields.contains(&0),
        10 | 15 => fields.contains(&1),
        11 => fields.contains(&0) || fields.contains(&3),
        _ => fields.contains(&0) || fields.contains(&1),
    };
    let mut newest: Option<(Identity, Source)> = None;
    for &format in inputs(kind)? {
        let mut source = Source::new(root, format);
        let identity = match source.read(None, needs_aux, &|| System.now_ns()) {
            Ok(Some(id)) => id,
            Ok(None) => continue,
            Err(_) if kind == 9 => continue,
            Err(error) => return Err(error),
        };
        if needs_aux && source.bytes.len() == format.sdk_size() {
            continue;
        }
        if newest
            .as_ref()
            .is_none_or(|(seen, _)| identity.stamp > seen.stamp)
        {
            newest = Some((identity, source));
        }
    }
    Ok(newest.and_then(|(_, source)| copy_fields(&source, kind, fields)))
}

/// Keep one SDK camera publication alive across a split GetEyeData request.
/// All views of its camera and predictor fields use the same file and timestamp.
pub struct EyeSnapshot {
    bundle: Option<Arc<Bundle>>,
    source: Source,
    stamp: u64,
}

#[derive(Clone, Copy)]
pub(crate) enum EyeReadTarget {
    Camera(Option<HostedRead>),
    Predictor(Option<HostedRead>, Option<HostedRead>),
}

/// Keep the complete SDK structure and its optional image from one open inode.
/// The Linux bridge needs the SDK's processed expression fields as well as the
/// module fields exposed by the original Windows synchronous getter.
pub(crate) fn read_snapshot_body(
    root: &Path,
    family: u16,
    target: EyeReadTarget,
    accept_eye_prediction: impl FnOnce(u64, Option<bool>) -> bool,
) -> io::Result<Option<Vec<u8>>> {
    let (format, source) = match family {
        2 => {
            let Some(mut camera) = read_eye_snapshot(root)? else {
                return Ok(None);
            };
            if camera.hosted_camera_capable() {
                let (EyeReadTarget::Camera(token) | EyeReadTarget::Predictor(token, _)) = target;
                let Some(output) = token.and_then(|t| camera.module_output(11, t)) else {
                    return Ok(None);
                };
                camera = output;
            }
            if let EyeReadTarget::Predictor(_, token) = target {
                if camera.hosted_capable() {
                    let Some(output) = token.and_then(|t| camera.module_output(14, t)) else {
                        return Ok(None);
                    };
                    camera = output;
                }
            }
            if !accept_eye_prediction(camera.stamp, camera.prediction_mode(14)) {
                return Ok(None);
            }
            (Format::Eye, camera.source)
        }
        3 => {
            let mut source = Source::new(root, Format::Lip(Version::V2));
            if source.read(None, true, &|| System.now_ns())?.is_none() {
                return Ok(None);
            }
            (Format::Lip(Version::V2), source)
        }
        _ => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "unknown SDK frame type",
            ))
        }
    };
    let legacy_end = eye_sdk::FRAME_BYTES + LEGACY_END;
    if format == Format::Eye && source.bytes.len() >= legacy_end {
        let aux = &source.bytes[eye_sdk::FRAME_BYTES..legacy_end];
        // The camera's raw measurements can differ from the processed SDK
        // prefix. Validate them independently before exposing the full body.
        let (verbose, legacy) = aux.split_at(VERBOSE_BYTES);
        eye_sdk::validate_verbose(verbose.try_into().unwrap())
            .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
        if legacy
            .as_chunks::<4>()
            .0
            .iter()
            .any(|word| !f32::from_le_bytes(*word).is_finite())
        {
            return Err(invalid("nonfinite legacy eye prediction"));
        }
    }
    Ok(Some(source.bytes))
}

pub fn read_eye_snapshot(root: &Path) -> io::Result<Option<EyeSnapshot>> {
    let mut source = Source::new(root, Format::Eye);
    let Some(id) = source.read(None, true, &|| System.now_ns())? else {
        return Ok(None);
    };
    let mut stamp = id.stamp;
    // Pin the same atomic camera and module views for a split SDK getter.
    // A missing bundle means no scheduled module has published a snapshot yet.
    let bundle = if let Some(owner) = source.camera_owner.or(source.owner) {
        Bundle::read(root, owner, stamp)?.map(Arc::new)
    } else {
        None
    };
    if let Some(b) = &bundle {
        stamp = b.camera_time;
        source.bytes.clear();
        source.bytes.extend_from_slice(b.camera());
    }
    Ok(Some(EyeSnapshot {
        source,
        stamp,
        bundle,
    }))
}

impl EyeSnapshot {
    pub(crate) fn hosted_camera_capable(&self) -> bool {
        self.source.camera_owner.is_some()
    }
    pub(crate) fn hosted_capable(&self) -> bool {
        self.source.owner.is_some()
    }
    pub(crate) fn module_output(&self, kind: i32, read: HostedRead) -> Option<Self> {
        let branch = self.bundle.as_ref()?.output(kind, read)?;
        let mut source = Source::new(self.source.path.parent()?, Format::Eye);
        source.owner = self.source.owner;
        source.camera_owner = self.source.camera_owner;
        source.bytes = branch.payload;
        source.prediction_modes[usize::from(kind == 14)] = branch.mode;
        Some(Self {
            source,
            stamp: branch.time,
            bundle: self.bundle.clone(),
        })
    }
    pub(crate) fn stamp(&self) -> u64 {
        self.stamp
    }
    pub(crate) fn prediction_mode(&self, kind: i32) -> Option<bool> {
        self.source.prediction_mode(kind)
    }

    pub fn fields(&self, kind: i32, fields: &[u16]) -> Option<Vec<Vec<u8>>> {
        if !matches!(kind, 11 | 12 | 14) || !valid_fields(kind, fields) {
            return None;
        }
        copy_fields(&self.source, kind, fields)
    }

    pub fn fresh(&self) -> bool {
        if let Some(owner) = self.source.camera_owner {
            let Some(root) = self.source.path.parent() else {
                return false;
            };
            let mut current = Source::new(root, Format::Eye);
            current
                .read(None, false, &|| System.now_ns())
                .ok()
                .flatten()
                .is_some()
                && current.camera_owner == Some(owner)
        } else {
            System.now_ns().is_ok_and(|now| fresh_at(self.stamp, now))
        }
    }

    pub fn wearable_only(&self) -> bool {
        self.source.wearable_only()
    }
}
