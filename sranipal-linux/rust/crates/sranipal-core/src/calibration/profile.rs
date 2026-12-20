//! Portable Linux calibration archives and the Windows `calibration.setpm`
//! container. The device payload is opaque. Only the v2 Linux checksum binds
//! the externally observed profile ID and tracker identity to those bytes.
use base64::{
    alphabet,
    engine::{general_purpose::GeneralPurpose, GeneralPurposeConfig},
    Engine,
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{borrow::Cow, fmt, fmt::Write};

pub const MAX_BLOB_BYTES: usize = crate::control::MAX_PAYLOAD - 9;
pub const MAX_ARCHIVE_BYTES: usize = 2 * MAX_BLOB_BYTES + 4096;
const MAX_METADATA: usize = 1024 * 1024;
const MAX_WINDOWS_PAYLOAD: usize = 16 * 1024 * 1024;
pub const MAX_WINDOWS_FILE_BYTES: usize = MAX_METADATA + MAX_WINDOWS_PAYLOAD + 8;

const V1: &str = "sranipal-linux-calibration-v1";
const V2: &str = "sranipal-linux-calibration-v2";
// Python accepts nonzero unused bits in the final digit with validate=True.
const BASE64: GeneralPurpose = GeneralPurpose::new(
    &alphabet::STANDARD,
    GeneralPurposeConfig::new().with_decode_allow_trailing_bits(true),
);

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Error(&'static str);

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.0)
    }
}

impl std::error::Error for Error {}

const MALFORMED: Error = Error("Malformed calibration archive");

/// Read the text encodings accepted by Python's JSON byte reader. Archives
/// written by the application are ASCII JSON with a trailing line feed.
fn json_text(raw: &[u8]) -> Result<Cow<'_, str>, Error> {
    let (width, little_endian, offset) = match raw {
        [0, 0, 0xfe, 0xff, ..] => (4, false, 4),
        [0xff, 0xfe, 0, 0, ..] => (4, true, 4),
        [0xfe, 0xff, ..] => (2, false, 2),
        [0xff, 0xfe, ..] => (2, true, 2),
        [0xef, 0xbb, 0xbf, ..] => (1, false, 3),
        [0, 0, _, _, ..] => (4, false, 0),
        [_, 0, 0, 0, ..] => (4, true, 0),
        [0, _, ..] => (2, false, 0),
        [_, 0, ..] => (2, true, 0),
        _ => (1, false, 0),
    };
    let data = &raw[offset..];
    match width {
        1 => std::str::from_utf8(data)
            .map(Cow::Borrowed)
            .map_err(|_| MALFORMED),
        2 => {
            let (words, rest) = data.as_chunks::<2>();
            if !rest.is_empty() {
                return Err(MALFORMED);
            }
            let units = words.iter().map(|&w| {
                if little_endian {
                    u16::from_le_bytes(w)
                } else {
                    u16::from_be_bytes(w)
                }
            });
            char::decode_utf16(units)
                .collect::<Result<String, _>>()
                .map(Cow::Owned)
                .map_err(|_| MALFORMED)
        }
        _ => {
            let (words, rest) = data.as_chunks::<4>();
            if !rest.is_empty() {
                return Err(MALFORMED);
            }
            words
                .iter()
                .map(|&w| {
                    let value = if little_endian {
                        u32::from_le_bytes(w)
                    } else {
                        u32::from_be_bytes(w)
                    };
                    char::from_u32(value).ok_or(MALFORMED)
                })
                .collect::<Result<String, _>>()
                .map(Cow::Owned)
        }
    }
}

/// Encode one JSON string with the Python writer's ASCII escape conventions.
fn push_json_string(out: &mut String, value: &str) {
    out.push('"');
    for unit in value.encode_utf16() {
        match unit {
            8 => out.push_str("\\b"),
            9 => out.push_str("\\t"),
            10 => out.push_str("\\n"),
            12 => out.push_str("\\f"),
            13 => out.push_str("\\r"),
            34 => out.push_str("\\\""),
            92 => out.push_str("\\\\"),
            0x20..=0x7e => out.push(char::from(unit as u8)),
            other => write!(out, "\\u{other:04x}").expect("string write"),
        }
    }
    out.push('"');
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Archive {
    device_identity: String,
    blob: Vec<u8>,
    profile_id: Option<u32>,
}

impl Archive {
    pub fn new(
        device_identity: String,
        blob: Vec<u8>,
        profile_id: Option<u32>,
    ) -> Result<Self, Error> {
        if device_identity.is_empty() || device_identity.chars().count() > 512 {
            return Err(Error("A stable device identity is required"));
        }
        if blob.is_empty() || blob.len() > MAX_BLOB_BYTES {
            return Err(Error("Expected nonempty bounded calibration data"));
        }
        Ok(Self {
            device_identity,
            blob,
            profile_id,
        })
    }

    pub fn device_identity(&self) -> &str {
        &self.device_identity
    }
    pub fn blob(&self) -> &[u8] {
        &self.blob
    }
    pub fn profile_id(&self) -> Option<u32> {
        self.profile_id
    }

    pub fn check_identity(&self, expected: &str) -> Result<(), Error> {
        if self.device_identity == expected {
            Ok(())
        } else {
            Err(Error("Archive format or device identity mismatch"))
        }
    }

    pub fn require_bound(&self) -> Result<(), Error> {
        if self.profile_id.is_some() {
            Ok(())
        } else {
            Err(Error(
                "Conditional restore requires an archive with an observed profile ID",
            ))
        }
    }

    pub fn checksum(&self) -> String {
        let mut hash = Sha256::new();
        if let Some(id) = self.profile_id {
            hash.update(id.to_le_bytes());
            hash.update((self.device_identity.len() as u32).to_le_bytes());
            hash.update(self.device_identity.as_bytes());
        }
        hash.update(&self.blob);
        format!("{:x}", hash.finalize())
    }

    /// Emit the same bytes as sort_keys=True, ensure_ascii=True in the existing writer.
    pub fn encode(&self) -> Vec<u8> {
        let mut out = String::with_capacity(
            self.blob.len().div_ceil(3) * 4 + self.device_identity.len() + 210,
        );
        out.push_str("{\"blob_base64\": \"");
        BASE64.encode_string(&self.blob, &mut out);
        out.push_str("\", \"device_identity\": ");
        push_json_string(&mut out, &self.device_identity);
        out.push_str(", \"format\": \"");
        out.push_str(if self.profile_id.is_some() { V2 } else { V1 });
        out.push('"');
        if let Some(id) = self.profile_id {
            write!(out, ", \"profile_id\": {id}").expect("string write");
        }
        writeln!(out, ", \"sha256\": \"{}\"}}", self.checksum()).expect("string write");
        out.into_bytes()
    }

    pub fn decode(raw: &[u8]) -> Result<Self, Error> {
        if raw.len() > MAX_ARCHIVE_BYTES {
            return Err(Error("Archive exceeds storage budget"));
        }
        // json.loads keeps the last value of a repeated key. Use an object map
        // so the same version, serial and checksum guard the selected payload.
        let parsed: Value = serde_json::from_str(&json_text(raw)?).map_err(|_| MALFORMED)?;
        let obj = parsed.as_object().ok_or(MALFORMED)?;
        let version = obj.get("format").ok_or(MALFORMED)?.as_str();
        let profile_id = match version {
            Some(V1) => None,
            Some(V2) => {
                let id = obj.get("profile_id").ok_or(MALFORMED)?;
                if id.is_null() {
                    return Err(Error("Missing profile ID"));
                }
                Some(
                    id.as_u64()
                        .and_then(|n| u32::try_from(n).ok())
                        .ok_or(Error("Profile ID must be uint32"))?,
                )
            }
            _ => return Err(Error("Unknown calibration archive format")),
        };
        if obj.len() != 4 + usize::from(profile_id.is_some())
            || !["blob_base64", "device_identity", "sha256"]
                .iter()
                .all(|key| obj.contains_key(*key))
        {
            return Err(Error("Unexpected archive fields"));
        }
        let identity = obj["device_identity"]
            .as_str()
            .ok_or(Error("A stable device identity is required"))?;
        let data = obj["blob_base64"].as_str().ok_or(MALFORMED)?;
        if data.len() > MAX_BLOB_BYTES.div_ceil(3) * 4 {
            return Err(Error("Expected nonempty bounded calibration data"));
        }
        let blob = BASE64
            .decode(data)
            .map_err(|_| Error("Invalid base64 calibration data"))?;
        let archive = Archive::new(identity.to_owned(), blob, profile_id)?;
        if Some(archive.checksum().as_str()) != obj["sha256"].as_str() {
            return Err(Error("Calibration checksum mismatch"));
        }
        Ok(archive)
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct WindowsProfile {
    pub profile_id: u32,
    pub metadata: Vec<u8>,
    pub archive: Archive,
}

impl WindowsProfile {
    pub fn decode(data: &[u8], device_identity: &str) -> Result<Self, Error> {
        if data.len() < 12 {
            return Err(Error("Truncated calibration profile"));
        }
        let (length, remaining) = data.split_first_chunk::<4>().expect("minimum file length");
        let metadata_size = u32::from_le_bytes(*length) as usize;
        if !(1..=MAX_METADATA).contains(&metadata_size) {
            return Err(Error("Invalid calibration profile metadata length"));
        }
        let (metadata, payload) = remaining
            .split_at_checked(metadata_size)
            .ok_or(Error("Truncated calibration profile metadata"))?;
        let (length, payload) = payload
            .split_first_chunk::<4>()
            .ok_or(Error("Truncated calibration profile metadata"))?;
        if metadata[0] != 1 {
            return Err(Error("Unsupported calibration profile version"));
        }
        let size = u32::from_le_bytes(*length) as usize;
        if !(5..=MAX_WINDOWS_PAYLOAD).contains(&size)
            || size - 4 > MAX_BLOB_BYTES
            || size != payload.len()
        {
            return Err(Error("Invalid calibration profile payload length"));
        }
        let (id, blob) = payload
            .split_first_chunk::<4>()
            .expect("validated payload length");
        Ok(Self {
            profile_id: u32::from_le_bytes(*id),
            metadata: metadata.to_vec(),
            archive: Archive::new(device_identity.to_owned(), blob.to_vec(), None)?,
        })
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum StartupAction {
    Unchanged,
    Apply,
    StartStop,
}

/// Both IDs must have been observed. A missing device ID requires waiting.
pub fn startup_action(device_id: u32, local_id: u32) -> StartupAction {
    if device_id == local_id {
        StartupAction::Unchanged
    } else if local_id == 0 {
        StartupAction::StartStop
    } else {
        StartupAction::Apply
    }
}

pub fn restore_required(device_id: u32, local_id: u32) -> bool {
    local_id != 0 && device_id != local_id
}

/// Select a restore after an acknowledged stop. A Windows or v1 archive
/// supplies its ID separately. A bound v2 archive must match that ID.
pub fn stop_restore(
    device_id: Option<u32>,
    local_id: u32,
    archive_identity: Option<&str>,
    archive_profile_id: Option<u32>,
    actual_identity: Option<&str>,
) -> Result<bool, Error> {
    if device_id.is_none() && local_id != 0 {
        return Err(Error("No device calibration profile ID observed"));
    }
    if archive_profile_id.is_some_and(|id| id != local_id) {
        return Err(Error(
            "Calibration archive profile ID does not match local profile ID",
        ));
    }
    if !device_id.is_some_and(|id| restore_required(id, local_id)) {
        return Ok(false);
    }
    let identity =
        archive_identity.ok_or(Error("A changed nonzero local profile requires an archive"))?;
    if Some(identity) != actual_identity {
        return Err(Error("Calibration archive does not match device identity"));
    }
    Ok(true)
}

#[cfg(test)]
mod tests;
