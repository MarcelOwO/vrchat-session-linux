//! Independently implemented SRanipal numerical/runtime components.
//! Model inference, devices and application lifecycles are separate layers.
#![forbid(unsafe_code)]

#[cfg(target_os = "linux")]
pub mod advanced_frequency;
pub mod calibration;
pub mod control;
pub mod eye;
pub mod eye_clock;
pub mod eye_reconnect;
pub mod eye_sdk;
pub mod gaze;
pub mod hid;
pub mod images;
pub mod inference;
pub mod lip;
pub mod model;
#[cfg(test)]
#[path = "../../../model_test_assets.rs"]
mod model_test_assets;
pub mod payload;
pub mod startup_metadata;
pub mod time_sync;
#[cfg(target_os = "linux")]
mod tracker_file;
pub mod tracking;
pub mod usb;
pub mod uvc;
pub mod wire;
