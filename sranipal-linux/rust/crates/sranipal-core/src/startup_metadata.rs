//! Platform-service startup from unit identity through tracker state and the
//! optional stream catalogue. The session broker matches successful replies
//! to their requests before passing the body to this state machine.
use crate::{
    control::{self, Reader},
    eye_reconnect::MAX_UNIT,
};
use serde::{Serialize, Serializer};
use std::fmt;

const UNIT: u32 = 1420;
const PROPERTIES: u32 = 1330;
const STATE: u32 = 1490;
const STREAM_TYPES: u32 = 1200;
const PROPERTIES_MIN_VERSION: u32 = 0x10004;

#[derive(Debug, Serialize, PartialEq, Eq)]
pub struct UnitInformation {
    pub serial: String,
    pub model: String,
    pub line: String,
    pub firmware: String,
}

#[derive(Debug, Serialize, PartialEq, Eq)]
#[serde(untagged)]
pub enum Property {
    Text(String),
    Boolean(bool),
}

/// The public dictionary iterates in the order each field first appeared.
/// Later records for the same field replace its value in place.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct TrackerProperties(pub Vec<(&'static str, Property)>);

impl Serialize for TrackerProperties {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.collect_map(self.0.iter().map(|(key, value)| (key, value)))
    }
}

#[derive(Debug, Serialize, PartialEq, Eq)]
pub struct TrackerState {
    pub fields: Vec<(u32, String)>,
    pub power_save_active: Option<bool>,
    pub device_paused: Option<bool>,
    pub calibration_active: Option<bool>,
}

#[derive(Debug, Serialize, PartialEq, Eq)]
pub struct StreamType {
    pub wire_id: u32,
    pub value: u32,
    pub platform_type: u32,
    pub text_1: String,
    pub text_2: String,
}

#[derive(Debug, Serialize, PartialEq, Eq)]
#[serde(untagged)]
pub enum MetadataUpdate {
    Unit(UnitInformation),
    Properties(TrackerProperties),
    State(TrackerState),
    StreamTypes(Vec<StreamType>),
}

#[derive(Debug, PartialEq, Eq)]
pub enum MetadataError {
    InvalidExpectedSerial,
    UnexpectedOpcode {
        expected: Option<u32>,
        actual: u32,
    },
    Codec(control::Error),
    EmptySerial,
    SerialMismatch,
    /// The Python service retains this validated unit record for diagnostics.
    UnsupportedVersion {
        version: u32,
        unit: UnitInformation,
    },
    MissingIntegrationType,
    InvalidPropertyBoolean(u32),
}

impl fmt::Display for MetadataError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidExpectedSerial => f.write_str("Expected unit serial must be nonempty bounded ASCII"),
            Self::UnexpectedOpcode { expected, actual } => write!(f, "Unexpected metadata opcode {actual} (expected {expected:?})"),
            Self::Codec(error) => write!(f, "Invalid metadata payload ({error:?})"),
            Self::EmptySerial => f.write_str("Unit serial is empty"),
            Self::SerialMismatch => f.write_str("Eye unit serial does not match the selected device"),
            Self::UnsupportedVersion { version, .. } => write!(f, "Tracker properties require protocol {PROPERTIES_MIN_VERSION} or newer; device selected {version}"),
            Self::MissingIntegrationType => f.write_str("Tracker properties omitted integration_type"),
            Self::InvalidPropertyBoolean(id) => write!(f, "Invalid boolean tracker property {id}"),
        }
    }
}

impl std::error::Error for MetadataError {}

impl From<control::Error> for MetadataError {
    fn from(value: control::Error) -> Self {
        Self::Codec(value)
    }
}

#[derive(Clone, Debug)]
pub struct StartupMetadata {
    version: u32,
    expected_serial: Option<String>,
    discover_streams: bool,
    next: Option<u32>,
}

impl StartupMetadata {
    pub fn validate_expected_serial(expected_serial: Option<&str>) -> Result<(), MetadataError> {
        if expected_serial.is_some_and(|s| {
            s.is_empty() || s.len() > MAX_UNIT || !s.is_ascii() || s.contains('\0')
        }) {
            return Err(MetadataError::InvalidExpectedSerial);
        }
        Ok(())
    }

    pub fn new(
        version: u32,
        expected_serial: Option<&str>,
        discover_streams: bool,
    ) -> Result<Self, MetadataError> {
        Self::validate_expected_serial(expected_serial)?;
        Ok(Self {
            version,
            expected_serial: expected_serial.map(str::to_owned),
            discover_streams,
            next: Some(UNIT),
        })
    }

    pub fn next_opcode(&self) -> Option<u32> {
        self.next
    }

    /// Unrelated replies leave the pending operation intact. Once a correlated
    /// reply is malformed or violates the session policy, this instance is
    /// terminal. A later session starts with a fresh identity query.
    pub fn accept(&mut self, opcode: u32, payload: &[u8]) -> Result<MetadataUpdate, MetadataError> {
        if self.next != Some(opcode) {
            return Err(MetadataError::UnexpectedOpcode {
                expected: self.next,
                actual: opcode,
            });
        }
        self.next = None;
        let data = control::decode_reply(opcode, 2, payload)?;
        let mut r = Reader::new(&data)?;
        let (update, next) = match opcode {
            UNIT => {
                let unit = UnitInformation {
                    serial: text(&mut r)?,
                    model: text(&mut r)?,
                    line: text(&mut r)?,
                    firmware: text(&mut r)?,
                };
                if unit.serial.is_empty() {
                    return Err(MetadataError::EmptySerial);
                }
                if self
                    .expected_serial
                    .as_ref()
                    .is_some_and(|serial| *serial != unit.serial)
                {
                    return Err(MetadataError::SerialMismatch);
                }
                if self.version < PROPERTIES_MIN_VERSION {
                    return Err(MetadataError::UnsupportedVersion {
                        version: self.version,
                        unit,
                    });
                }
                (MetadataUpdate::Unit(unit), Some(PROPERTIES))
            }
            PROPERTIES => (MetadataUpdate::Properties(properties(&mut r)?), Some(STATE)),
            STATE => {
                let record = control::tracker_record(&data, &[0; 48])?;
                let observed = |offset| (record[offset + 4] != 0).then_some(record[offset] == 1);
                let mut fields = Vec::new();
                for _ in 0..r.le()? {
                    fields.push((r.le()?, text(&mut r)?));
                }
                let state = TrackerState {
                    fields,
                    power_save_active: observed(0),
                    device_paused: observed(16),
                    calibration_active: observed(32),
                };
                (
                    MetadataUpdate::State(state),
                    self.discover_streams.then_some(STREAM_TYPES),
                )
            }
            STREAM_TYPES => {
                let mut streams = Vec::new();
                for _ in 0..r.le()? {
                    streams.push(StreamType {
                        wire_id: r.le()?,
                        value: r.le()?,
                        platform_type: r.le()?,
                        text_1: text(&mut r)?,
                        text_2: text(&mut r)?,
                    });
                }
                (MetadataUpdate::StreamTypes(streams), None)
            }
            _ => unreachable!("only the metadata sequence supplies a pending opcode"),
        };
        r.finish()?;
        self.next = next;
        Ok(update)
    }
}

fn text_bytes<'a>(r: &mut Reader<'a>) -> control::Result<&'a [u8]> {
    let length = r.le()? as usize;
    r.take(length)
}

fn text(r: &mut Reader<'_>) -> control::Result<String> {
    Ok(latin1(text_bytes(r)?))
}

fn latin1(value: &[u8]) -> String {
    value.iter().copied().map(char::from).collect()
}

fn properties(r: &mut Reader<'_>) -> Result<TrackerProperties, MetadataError> {
    let mut out = TrackerProperties::default();
    for _ in 0..r.le()? {
        let id = r.le()?;
        let bytes = text_bytes(r)?;
        let (key, value) = match id {
            1 | 5 | 7 => {
                let flag = match bytes {
                    b"true" => true,
                    b"false" => false,
                    _ => return Err(MetadataError::InvalidPropertyBoolean(id)),
                };
                let key = match id {
                    1 => "field_1",
                    5 => "field_5",
                    _ => "field_7",
                };
                (key, Property::Boolean(flag))
            }
            _ => {
                let (name, limit) = match id {
                    0 => ("integration_type", 119),
                    3 => ("platform_type", 119),
                    4 => ("sub_platform_type", 119),
                    8 => ("lot_id", 64),
                    9 => ("integration_id", 64),
                    10 => ("calibration_version", 119),
                    11 => ("calibration_date", 119),
                    _ => continue,
                };
                (
                    name,
                    Property::Text(latin1(&bytes[..bytes.len().min(limit)])),
                )
            }
        };
        if let Some((_, previous)) = out.0.iter_mut().find(|(name, _)| *name == key) {
            *previous = value;
        } else {
            out.0.push((key, value));
        }
    }
    if !out.0.iter().any(|(key, _)| *key == "integration_type") {
        return Err(MetadataError::MissingIntegrationType);
    }
    Ok(out)
}

#[cfg(test)]
mod tests;
