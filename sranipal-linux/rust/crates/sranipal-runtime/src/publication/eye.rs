use super::*;
use crate::{
    eye_modules::{self, CameraRecord, Cookie, Published, WEARABLE_SIZE},
    eye_processing::{EyeOutput, HostedCamera, HostedPrediction, IMAGE_BYTES, IMAGE_PAYLOAD_BYTES},
};
use sranipal_core::{eye::Version, eye_sdk::FRAME_BYTES, gaze::VERBOSE_BYTES};
use std::io::Read;

const CAMERA_ANNOUNCEMENT: &str = "eye-camera.ready";
const CAMERA_READY: &[u8; 8] = b"SREYEC01";

/// Only a streaming generation holds the record lock. An unlocked record
/// from a closed or dead producer carries no camera state.
pub(crate) fn announced_camera_images(root: &Path) -> Option<bool> {
    let bytes: [u8; 9] = read_locked_record(&root.join(CAMERA_ANNOUNCEMENT))?;
    (&bytes[..8] == CAMERA_READY && bytes[8] <= 1).then_some(bytes[8] != 0)
}

#[derive(Default)]
enum Hosted {
    #[default]
    Unprobed,
    Unsupported,
    Ready(Box<ModuleWriter>),
}

struct ModuleWriter {
    owner: Cookie,
    // Last continuous frame remains available to clients using the original predictor protocol.
    camera: Vec<u8>,
    scheduled_camera: Option<(Vec<u8>, CameraRecord)>,
    camera_ns: u64,
    active_frame: Option<File>,
    connection: Option<File>,
    revision: u64,
    branches: [Option<Published>; 2],
    buffer: Vec<u8>,
}

impl ModuleWriter {
    fn set(
        &mut self,
        version: Version,
        prediction: Option<&HostedPrediction>,
        ns: u64,
    ) -> Result<()> {
        self.revision = self
            .revision
            .checked_add(1)
            .ok_or(Error::Invalid("eye publication counter exhausted"))?;
        self.branches[usize::from(version == Version::V2)] = prediction.map(|p| Published {
            prediction: p.clone(),
            revision: self.revision,
            time: ns,
        });
        Ok(())
    }

    fn publish_camera(&mut self, camera: &HostedCamera, ns: u64) -> Result<()> {
        let size = self.camera.len();
        let valid_image = match (size, &camera.image) {
            (IMAGE_PAYLOAD_BYTES, Some(image)) => image.len() == IMAGE_BYTES,
            (WEARABLE_SIZE, None) => true,
            _ => false,
        };
        if camera.generation == 0 || !valid_image {
            return Err(Error::Invalid("invalid hosted camera frame"));
        }
        self.revision = self
            .revision
            .checked_add(1)
            .ok_or(Error::Invalid("eye publication counter exhausted"))?;
        let record = CameraRecord {
            generation: camera.generation,
            revision: self.revision,
            time: ns,
        };
        let (payload, metadata) = self
            .scheduled_camera
            .get_or_insert_with(|| (vec![0; size], record));
        // Only the camera fields belong to this module. The selected predictor
        // supplies its own metadata, expressions and preview on a combined read.
        payload.resize(size, 0);
        payload[4..8].copy_from_slice(&camera.sequence.to_le_bytes());
        payload[8..12].copy_from_slice(&camera.timestamp.to_le_bytes());
        payload[16..16 + VERBOSE_BYTES].copy_from_slice(&camera.verbose);
        payload[FRAME_BYTES..WEARABLE_SIZE].copy_from_slice(&camera.verbose);
        if let Some(image) = &camera.image {
            let start = WEARABLE_SIZE + 24;
            payload[start..start + IMAGE_BYTES].copy_from_slice(image);
        }
        *metadata = record;
        Ok(())
    }

    fn flush(&mut self, publisher: &mut Publisher) -> Result<()> {
        if self.camera.is_empty() {
            return Ok(());
        }
        let (camera, camera_record) = match &self.scheduled_camera {
            Some((frame, record)) => (frame, Some(*record)),
            None => (&self.camera, None),
        };
        let kind = if camera.len() == WEARABLE_SIZE {
            eye_modules::WEARABLE_KIND
        } else {
            eye_modules::KIND
        };
        eye_modules::encode(self.owner, camera, &self.branches, &mut self.buffer)?;
        publisher
            .write_frame(
                eye_modules::NAME,
                kind,
                &self.buffer,
                &[],
                self.camera_ns,
                FrameAttributes {
                    camera_record,
                    ..Default::default()
                },
            )
            .map(drop)
    }
}

/// Cooperative ownership of the continuous eye frame and its hosted module outputs.
pub struct EyePublisher(Publisher, Hosted);

impl EyePublisher {
    pub fn new(root: &Path) -> Result<Self> {
        let files = Publisher::with_names(root, &["eye"], false)?;
        let path = "eye-modules.frame";
        if stat_at(&files.directory, path)?.is_some_and(|st| {
            st.st_mode & libc::S_IFMT == libc::S_IFREG && st.st_uid == unsafe { libc::getuid() }
        }) {
            unlink_at(&files.directory, path)?;
        }
        Ok(Self(files, Hosted::Unprobed))
    }

    /// Give one generation its own frame-inode ownership while the supervisor
    /// holds the same flock across discovery, USB disconnect and retry delays.
    pub(crate) fn generation(&self) -> Result<Self> {
        if self.0.closed {
            return Err(Error::Closed);
        }
        let locks = self
            .0
            .locks
            .iter()
            .map(File::try_clone)
            .collect::<io::Result<_>>()?;
        Ok(Self(
            Publisher {
                directory: self.0.directory.try_clone()?,
                locks,
                names: self.0.names,
                owned: BTreeMap::new(),
                preview: false,
                closed: false,
            },
            Hosted::Unprobed,
        ))
    }

    /// Verify this filesystem can publish module predictions before acknowledging
    /// a control change. The probe inode never becomes visible as an SDK frame.
    pub fn check_hosted_prediction(&self) -> Result<()> {
        if self.0.closed {
            return Err(Error::Closed);
        }
        let (name, file) = temporary_at(&self.0.directory, "prediction-check")?;
        unlink_at(&self.0.directory, &name)?;
        crate::eye_projection::Prediction {
            legacy: [0.; 6],
            modern: [0.; 30],
            modes: [None; 2],
        }
        .write(&file)?;
        Ok(())
    }

    /// Advertise the camera worker in either acquisition mode and the predictors
    /// only on stereo frames.
    pub fn enable_hosted(&mut self) -> Result<()> {
        if self.0.closed {
            return Err(Error::Closed);
        }
        if !matches!(self.1, Hosted::Unprobed) {
            return Ok(());
        }
        let mut owner = [0; 16];
        File::open("/dev/urandom")?.read_exact(&mut owner)?;
        let (name, file) = temporary_at(&self.0.directory, "eye-module-check")?;
        unlink_at(&self.0.directory, &name)?;
        match eye_modules::mark_camera(&file, &owner) {
            Ok(()) => {
                self.1 = Hosted::Ready(Box::new(ModuleWriter {
                    owner,
                    camera: Vec::new(),
                    scheduled_camera: None,
                    camera_ns: 0,
                    active_frame: None,
                    connection: None,
                    revision: 0,
                    branches: [None, None],
                    buffer: Vec::new(),
                }))
            }
            Err(e) if matches!(e.raw_os_error(), Some(libc::EOPNOTSUPP | libc::ENOSYS)) => {
                self.1 = Hosted::Unsupported
            }
            Err(e) => return Err(e.into()),
        }
        Ok(())
    }

    /// Advertise a streaming camera before the first measurement. The
    /// supervisor's writer reservation also covers discovery and cannot do this.
    pub fn announce_streaming(&mut self, images: bool) -> Result<()> {
        self.enable_hosted()?;
        if let Hosted::Ready(writer) = &mut self.1 {
            let mut record = [0; 9];
            record[..8].copy_from_slice(CAMERA_READY);
            record[8] = u8::from(images);
            writer.connection = Some(publish_locked_record(
                &self.0.directory,
                CAMERA_ANNOUNCEMENT,
                &record,
            )?);
        }
        Ok(())
    }

    pub fn clear_hosted_camera(&mut self) -> Result<()> {
        if self.0.closed {
            return Err(Error::Closed);
        }
        let Hosted::Ready(writer) = &mut self.1 else {
            return Err(Error::Invalid("hosted camera output unavailable"));
        };
        let Some(previous) = writer.scheduled_camera.take() else {
            return Ok(());
        };
        if let Err(error) = writer.flush(&mut self.0) {
            writer.scheduled_camera = Some(previous);
            return Err(error);
        }
        Ok(())
    }

    pub fn set_hosted_prediction(
        &mut self,
        version: Version,
        next: Option<&HostedPrediction>,
        now_ns: u64,
    ) -> Result<()> {
        if self.0.closed {
            return Err(Error::Closed);
        }
        let Hosted::Ready(writer) = &mut self.1 else {
            return Err(Error::Invalid("hosted eye outputs unavailable"));
        };
        let slot = usize::from(version == Version::V2);
        if next.is_none() && writer.branches[slot].is_none() {
            return Ok(());
        }
        let previous = writer.branches[slot].clone();
        let revision = writer.revision;
        writer.set(version, next, now_ns)?;
        if let Err(error) = writer.flush(&mut self.0) {
            writer.branches[slot] = previous;
            writer.revision = revision;
            return Err(error);
        }
        Ok(())
    }

    pub fn publish(&mut self, frame: &EyeOutput, now_ns: u64) -> Result<()> {
        if self.0.closed {
            return Err(Error::Closed);
        }
        let mut attributes = FrameAttributes {
            prediction: frame.hosted.as_ref(),
            ..Default::default()
        };
        if let Hosted::Ready(writer) = &mut self.1 {
            let size = frame.payload().len();
            if matches!(size, IMAGE_PAYLOAD_BYTES | WEARABLE_SIZE) {
                attributes.camera_owner = Some(writer.owner);
                if size == IMAGE_PAYLOAD_BYTES {
                    attributes.owner = Some(writer.owner);
                }
                if writer.camera.len() != size {
                    writer.scheduled_camera = None;
                    writer.branches = [None, None];
                }
                writer.camera.clear();
                writer.camera.extend(frame.payload());
                writer.camera_ns = now_ns;
                if let Some(camera) = &frame.module_camera {
                    writer.publish_camera(camera, now_ns)?;
                }
                for p in frame.module_predictions.iter().flatten() {
                    writer.set(p.version, Some(p), now_ns)?;
                }
                if writer.scheduled_camera.is_some() || writer.branches.iter().any(Option::is_some)
                {
                    writer.flush(&mut self.0)?;
                }
            }
        }
        let leased = attributes.camera_owner.is_some();
        let file = self
            .0
            .write_frame("eye", 2, frame.payload(), &[], now_ns, attributes)?;
        if let Hosted::Ready(writer) = &mut self.1 {
            writer.active_frame = leased.then_some(file);
        }
        Ok(())
    }

    pub fn close(&mut self) -> Result<()> {
        if let Hosted::Ready(writer) = &mut self.1 {
            writer.active_frame.take();
            writer.connection.take();
        }
        self.0.close()
    }
}
