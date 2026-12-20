//! Linux facial-camera inventory and selection. Enumeration reads sysfs only;
//! automatic selection calls an explicit, identity-bound read-only probe.
use super::{
    error,
    sys::{Kernel, System},
    Candidate, Error, Kind, Result,
};
use sha2::{Digest, Sha256};
use std::{
    fmt::Write,
    path::{Path, PathBuf},
};
pub const MAX_CAMERAS: usize = 1024;
pub const MAX_ENTRIES: usize = 4096;
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Camera {
    pub candidate: Candidate,
    pub priority: u32,
}
pub fn priority(usb_id: Option<&str>, name: &str) -> Option<u32> {
    if usb_id == Some("0bb4:0321") || name == "HTC Multimedia Camera" {
        Some(0)
    } else if name == "USB Camera-OV580" {
        Some(1)
    } else {
        None
    }
}
pub trait Inventory {
    fn entries(&mut self, path: &Path) -> Result<Vec<String>>;
    fn is_file(&mut self, path: &Path) -> bool;
    fn resolve(&mut self, path: &Path) -> Result<PathBuf>;
    fn bytes(&mut self, path: &Path) -> Result<Vec<u8>>;
}
impl Inventory for System {
    fn entries(&mut self, path: &Path) -> Result<Vec<String>> {
        let mut names = Vec::new();
        let entries = match std::fs::read_dir(path) {
            Ok(v) => v,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(names),
            Err(e) => return Err(e.into()),
        };
        for (i, entry) in entries.enumerate() {
            if i >= MAX_ENTRIES {
                return Err(Error {
                    kind: Kind::Invalid,
                    errno: libc::EOVERFLOW,
                });
            }
            let entry = entry?;
            if let Some(name) = entry.file_name().to_str() {
                names.push(name.to_owned());
            }
        }
        Ok(names)
    }
    fn is_file(&mut self, path: &Path) -> bool {
        path.is_file()
    }
    fn resolve(&mut self, path: &Path) -> Result<PathBuf> {
        Kernel::resolve(self, path).map_err(Into::into)
    }
    fn bytes(&mut self, path: &Path) -> Result<Vec<u8>> {
        Kernel::bytes(self, path).map_err(Into::into)
    }
}
fn trim(text: &str) -> &str {
    text.trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
}
fn text<I: Inventory>(io: &mut I, path: &Path) -> Result<String> {
    let raw = io.bytes(path)?;
    let s = std::str::from_utf8(&raw).map_err(|_| error(Kind::Invalid))?;
    Ok(trim(s).to_owned())
}
fn index(value: &str) -> Result<Option<u32>> {
    let value = value.strip_prefix('+').unwrap_or(value);
    if value.starts_with('-') && value[1..].bytes().all(|c| c.is_ascii_digit()) && value.len() > 1 {
        return if value[1..].bytes().all(|c| c == b'0') {
            Ok(Some(0))
        } else {
            Err(error(Kind::Invalid))
        };
    }
    if value.is_empty() || !value.bytes().all(|c| c.is_ascii_digit()) {
        return Ok(None);
    }
    value.parse().map(Some).map_err(|_| error(Kind::Invalid))
}
fn record<I: Inventory>(io: &mut I, root: &Path, node: &str) -> Result<Option<Camera>> {
    let entry = root.join("class/video4linux").join(node);
    let name = text(io, &entry.join("name"))?;
    let interface = io.resolve(&entry.join("device"))?;
    let mut usb_id = None;
    let mut usb_parent = None;
    for parent in interface.ancestors() {
        if io.is_file(&parent.join("idVendor")) && io.is_file(&parent.join("idProduct")) {
            let vendor = text(io, &parent.join("idVendor"))?.to_lowercase();
            let product = text(io, &parent.join("idProduct"))?.to_lowercase();
            if [vendor.as_str(), product.as_str()]
                .iter()
                .all(|s| s.len() == 4 && s.bytes().all(|c| c.is_ascii_hexdigit()))
            {
                usb_id = Some(format!("{vendor}:{product}"));
            }
            usb_parent = Some(parent);
            break;
        }
    }
    let Some(priority) = priority(usb_id.as_deref(), &name) else {
        return Ok(None);
    };
    let mut serial = None;
    if let Some(parent) = usb_parent {
        match io.bytes(&parent.join("serial")) {
            Ok(mut raw) => {
                while raw.last() == Some(&b'\n') {
                    raw.pop();
                }
                if !raw.is_empty() {
                    serial = Some(raw);
                }
            }
            Err(e) if e.kind == Kind::Io && e.errno == libc::ENOENT => {}
            Err(e) => return Err(e),
        }
    }
    let index = match text(io, &entry.join("index")) {
        Ok(v) => index(&v)?,
        Err(e) if e.kind == Kind::Io && e.errno == libc::ENOENT => None,
        Err(e) => return Err(e),
    };
    let candidate = Candidate {
        node: format!("/dev/{node}"),
        interface,
        usb_id,
        name,
        index,
        serial,
        sysfs: root.to_owned(),
    };
    candidate.validate()?;
    Ok(Some(Camera {
        candidate,
        priority,
    }))
}
pub fn discover<I: Inventory>(io: &mut I, root: &Path) -> Result<Vec<Camera>> {
    if !root.is_absolute()
        || root.as_os_str().len() > 4096
        || root.as_os_str().as_encoded_bytes().contains(&0)
    {
        return Err(error(Kind::Invalid));
    }
    let mut names = io.entries(&root.join("class/video4linux"))?;
    if names.len() > MAX_ENTRIES {
        return Err(error(Kind::Invalid));
    }
    names.sort();
    let mut cameras = Vec::new();
    for name in names {
        let suffix = name.strip_prefix("video").unwrap_or("");
        if suffix.is_empty() || !suffix.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        match record(io, root, &name) {
            Ok(Some(camera)) => {
                if cameras.len() == MAX_CAMERAS {
                    return Err(error(Kind::Invalid));
                }
                cameras.push(camera);
            }
            Ok(None) => {}
            Err(e)
                if e.kind == Kind::Io
                    && matches!(
                        e.errno,
                        libc::ENOENT | libc::ENODEV | libc::ENXIO | libc::ESHUTDOWN
                    ) => {}
            Err(e) => return Err(e),
        }
    }
    cameras.sort_by(|a, b| (a.priority, &a.candidate.node).cmp(&(b.priority, &b.candidate.node)));
    Ok(cameras)
}
fn quoted(s: &str, out: &mut String) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ch if !(' '..'\u{7f}').contains(&ch) => {
                let mut units = [0; 2];
                for unit in ch.encode_utf16(&mut units) {
                    write!(out, "\\u{unit:04x}").unwrap();
                }
            }
            ch => out.push(ch),
        }
    }
    out.push('"');
}
/// SHA256 of the Python-compatible compact, ensure_ascii JSON identity tuple.
/// Node number and selection priority deliberately do not participate.
pub fn camera_id(c: &Candidate) -> Result<String> {
    c.validate()?;
    let mut raw = String::from("[");
    quoted(
        c.interface.to_str().ok_or_else(|| error(Kind::Invalid))?,
        &mut raw,
    );
    raw.push(',');
    if let Some(id) = &c.usb_id {
        quoted(id, &mut raw)
    } else {
        raw.push_str("null")
    };
    raw.push(',');
    quoted(&c.name, &mut raw);
    raw.push(',');
    if let Some(index) = c.index {
        write!(raw, "{index}").unwrap()
    } else {
        raw.push_str("null")
    };
    raw.push(',');
    if let Some(serial) = &c.serial {
        let mut hex = String::with_capacity(serial.len() * 2);
        for byte in serial {
            write!(hex, "{byte:02x}").unwrap();
        }
        quoted(&hex, &mut raw);
    } else {
        raw.push_str("null")
    };
    raw.push(']');
    Ok(format!("{:x}", Sha256::digest(raw.as_bytes())))
}
#[derive(Clone, Copy)]
pub enum Choice<'a> {
    Preferred,
    Node(&'a str),
    Auto { confirmed: bool },
    Reconnect(&'a Candidate),
}
fn unique(indices: Vec<usize>) -> Result<usize> {
    match indices.len() {
        0 => Err(error(Kind::NotFound)),
        1 => Ok(indices[0]),
        _ => Err(error(Kind::Ambiguous)),
    }
}
fn auto<F>(
    cameras: &[Camera],
    eligible: &[usize],
    confirmed_only: bool,
    probe: &mut F,
) -> Result<usize>
where
    F: FnMut(&Candidate) -> Result<Option<bool>>,
{
    let mut ranks: Vec<_> = eligible.iter().map(|i| cameras[*i].priority).collect();
    ranks.sort_unstable();
    ranks.dedup();
    let mut unavailable = false;
    for rank in ranks {
        let mut confirmed = Vec::new();
        let mut untested = Vec::new();
        for &i in eligible {
            if cameras[i].priority != rank {
                continue;
            }
            match probe(&cameras[i].candidate) {
                Ok(Some(true)) => confirmed.push(i),
                Ok(Some(false)) => {}
                Ok(None) => {
                    unavailable = true;
                    if !confirmed_only {
                        untested.push(i);
                    }
                }
                Err(e)
                    if e.kind == Kind::Identity
                        || matches!(
                            e.errno,
                            libc::ENOENT | libc::ENODEV | libc::ENXIO | libc::ESHUTDOWN
                        ) => {}
                Err(e) => return Err(e),
            }
        }
        if !confirmed.is_empty() {
            return unique(confirmed);
        }
        if !untested.is_empty() {
            return unique(untested);
        }
    }
    Err(error(if confirmed_only && unavailable {
        Kind::Unconfirmed
    } else {
        Kind::NotFound
    }))
}
pub fn select<F>(cameras: &[Camera], choice: Choice<'_>, mut probe: F) -> Result<usize>
where
    F: FnMut(&Candidate) -> Result<Option<bool>>,
{
    if cameras.len() > MAX_CAMERAS {
        return Err(error(Kind::Invalid));
    }
    for c in cameras {
        c.candidate.validate()?;
    }
    match choice {
        Choice::Preferred => {
            let rank = cameras.iter().map(|c| c.priority).min();
            unique(
                cameras
                    .iter()
                    .enumerate()
                    .filter_map(|(i, c)| (Some(c.priority) == rank).then_some(i))
                    .collect(),
            )
        }
        Choice::Node(node) => unique(
            cameras
                .iter()
                .enumerate()
                .filter_map(|(i, c)| (c.candidate.node == node).then_some(i))
                .collect(),
        ),
        Choice::Auto { confirmed } => auto(
            cameras,
            &(0..cameras.len()).collect::<Vec<_>>(),
            confirmed,
            &mut probe,
        ),
        Choice::Reconnect(original) => {
            original.validate()?;
            let indices: Vec<_> = cameras
                .iter()
                .enumerate()
                .filter_map(|(i, c)| {
                    let c = &c.candidate;
                    (c.interface == original.interface
                        && c.usb_id == original.usb_id
                        && c.name == original.name
                        && original.index.is_none_or(|index| c.index == Some(index))
                        && original
                            .serial
                            .as_ref()
                            .is_none_or(|serial| c.serial.as_ref() == Some(serial)))
                    .then_some(i)
                })
                .collect();
            match indices.len() {
                0 => Err(error(Kind::Reconnect)),
                1 => Ok(indices[0]),
                _ => auto(cameras, &indices, false, &mut probe),
            }
        }
    }
}
#[cfg(test)]
mod tests;
