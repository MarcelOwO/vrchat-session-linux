//! Optional advanced gaze-rate restoration, after calibration and before gaze.
use super::{StartupError, SUBSCRIBE};
use sranipal_core::{advanced_frequency, control};
use std::path::{Path, PathBuf};

pub(super) const QUERY: u32 = 1670;
pub(super) const SET: u32 = 1660;
const CHECKING: &str = "checking_capability";

#[derive(Debug, Clone, serde::Serialize)]
pub struct StartupFrequencyStatus {
    pub outcome: &'static str,
    pub write_unconfirmed: bool,
    pub saved_hz: Option<u32>,
    pub selected_mode: Option<u32>,
}

pub(super) struct FrequencySync {
    pub directory: Option<PathBuf>,
    pub status: StartupFrequencyStatus,
}

impl FrequencySync {
    pub fn new(directory: Option<PathBuf>) -> Self {
        Self {
            status: StartupFrequencyStatus {
                outcome: if directory.is_some() {
                    "pending"
                } else {
                    "disabled"
                },
                write_unconfirmed: false,
                saved_hz: None,
                selected_mode: None,
            },
            directory,
        }
    }

    pub fn load(&mut self, directory: &Path, serial: &str) -> u32 {
        match advanced_frequency::local_path(directory, serial)
            .and_then(|path| advanced_frequency::load(&path))
        {
            Ok(Some(hz)) => {
                self.status.saved_hz = Some(hz);
                self.status.outcome = CHECKING;
                return QUERY;
            }
            Ok(None) => self.status.outcome = "no_saved_rate",
            Err(_) => self.status.outcome = "invalid_saved_setting",
        }
        SUBSCRIBE
    }

    pub fn reply(&mut self, opcode: u32, status: u32, body: &[u8]) -> u32 {
        if opcode == SET {
            self.status.write_unconfirmed = status == 0 && !body.is_empty();
            self.status.outcome = if status != 0 {
                "rejected"
            } else if self.status.write_unconfirmed {
                "uncertain"
            } else {
                "applied"
            };
            return SUBSCRIBE;
        }
        if status != 0 {
            self.status.outcome = "unavailable";
            return SUBSCRIBE;
        }
        let Ok(modes) = control::advanced_frequency_pairs(body) else {
            self.status.outcome = "invalid_advertisement";
            return SUBSCRIBE;
        };
        if self.status.outcome == CHECKING {
            if modes.len() > 1 {
                self.status.outcome = "selecting_rate";
                return QUERY;
            }
            self.status.outcome = "unavailable";
            return SUBSCRIBE;
        }

        let hz = self
            .status
            .saved_hz
            .expect("only a saved rate starts selection");
        if let Some(mode) = advanced_frequency::select_mode(&modes, hz) {
            self.status.selected_mode = Some(mode);
            return SET;
        }
        self.status.outcome = "rate_unavailable";
        SUBSCRIBE
    }

    pub fn set_payload(&self) -> Result<Vec<u8>, StartupError> {
        let mode = self.status.selected_mode.expect("mode selected before set");
        let hz = self
            .status
            .saved_hz
            .expect("only a saved rate starts selection");
        let mut args = [0; 8];
        args[..4].copy_from_slice(&mode.to_le_bytes());
        args[4..].copy_from_slice(&hz.to_le_bytes());
        control::command_payload(SET, &args).map_err(StartupError::Codec)
    }

    pub fn expire(&mut self) {
        self.status.outcome = if self.status.write_unconfirmed {
            "uncertain"
        } else {
            "query_timed_out"
        };
    }
}
