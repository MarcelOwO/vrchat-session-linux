//! Native facial capture and recorded eye-event processing for the Linux SDK.
pub mod callback_hub;
pub mod eye_acquisition;
mod eye_calibration;
pub mod eye_connection;
pub mod eye_device;
pub mod eye_events;
pub mod eye_link;
mod eye_modules;
pub mod eye_parameters;
pub mod eye_processing;
mod eye_projection;
pub mod eye_replay;
pub mod eye_shutdown;
pub mod eye_startup;
pub mod eye_stream;
pub mod eye_supervisor;
pub mod eye_wake;
pub mod facial;
pub mod facial_diagnostics;
pub mod file_callback_frames;
pub mod hosted_input;
mod local_endpoint;
pub mod master_listener;
pub mod master_transport;
pub mod master_wire;
#[cfg(test)]
#[path = "../../../model_test_assets.rs"]
mod model_test_assets;
pub mod module_registry;
pub mod publication;
pub mod replay;
pub mod sdk_host;
use std::{fmt, io};
#[derive(Debug)]
pub enum Error {
    Invalid(&'static str),
    Model(sranipal_core::model::Error),
    Camera(sranipal_v4l2::Error),
    Io(io::Error),
    WriterBusy(String),
    Closed,
    NoFreshOutput,
}
impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(s) => write!(f, "{s}"),
            Self::Model(e) => write!(f, "{e}"),
            Self::Camera(e) => write!(f, "camera {:?} (errno {})", e.kind, e.errno),
            Self::Io(e) => write!(f, "{e}"),
            Self::WriterBusy(name) => write!(f, "{name} output already has a writer"),
            Self::NoFreshOutput => write!(f, "No fresh facial SDK frame at the end of capture"),
            Self::Closed => write!(f, "runtime is closed"),
        }
    }
}
impl std::error::Error for Error {}
impl From<io::Error> for Error {
    fn from(e: io::Error) -> Self {
        Self::Io(e)
    }
}
impl From<sranipal_core::model::Error> for Error {
    fn from(e: sranipal_core::model::Error) -> Self {
        Self::Model(e)
    }
}
impl From<sranipal_v4l2::Error> for Error {
    fn from(e: sranipal_v4l2::Error) -> Self {
        Self::Camera(e)
    }
}
pub type Result<T> = std::result::Result<T, Error>;
pub fn monotonic_ns() -> Result<u64> {
    use sranipal_v4l2::sys::Kernel;
    Ok(sranipal_v4l2::sys::System.now_ns()?)
}
pub fn read_bounded(path: &std::path::Path, max: usize) -> Result<Vec<u8>> {
    use io::Read;
    let mut raw = Vec::new();
    std::fs::File::open(path)?
        .take(max as u64 + 1)
        .read_to_end(&mut raw)?;
    if raw.len() > max {
        return Err(Error::Invalid("file exceeds size limit"));
    }
    Ok(raw)
}
