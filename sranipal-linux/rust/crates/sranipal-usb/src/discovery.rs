//! Read-only Linux sysfs inventory. Opening and verifying a selected device
//! belongs to the USB or HID owner. A shared hub alone cannot identify a unit.
use sranipal_core::hid;
use std::{
    fs::{self, OpenOptions},
    io::{self, Read},
    os::unix::fs::OpenOptionsExt,
    path::Path,
};

pub const MAX_ENTRIES: usize = 4096;
const SYSFS_TEXT_MAX: usize = 65536;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UsbCandidate {
    pub sysfs_name: String,
    pub device_node: String,
    pub topology: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HidCandidate {
    pub node: String,
    pub usb_topology: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    NotFound,
    Ambiguous(usize),
    InvalidTopology,
    InventoryLimit,
    Io(i32),
}

impl From<io::Error> for Error {
    fn from(error: io::Error) -> Self {
        Self::Io(
            error
                .raw_os_error()
                .unwrap_or(if error.kind() == io::ErrorKind::InvalidData {
                    libc::EINVAL
                } else {
                    libc::EIO
                }),
        )
    }
}

/// A missing class or a row removed during enumeration yields no candidate.
fn if_present<T>(result: io::Result<T>) -> Result<Option<T>, Error> {
    match result {
        Ok(value) => Ok(Some(value)),
        Err(error)
            if matches!(
                error.raw_os_error(),
                Some(libc::ENOENT | libc::ENODEV | libc::ENXIO | libc::ESHUTDOWN)
            ) =>
        {
            Ok(None)
        }
        Err(error) => Err(error.into()),
    }
}

fn entries(dir: &Path) -> Result<Vec<String>, Error> {
    let Some(iter) = if_present(fs::read_dir(dir))? else {
        return Ok(Vec::new());
    };
    let mut result = Vec::new();
    for (i, entry) in iter.enumerate() {
        if i >= MAX_ENTRIES {
            // Never pretend that a partial inventory is unambiguous.
            return Err(Error::InventoryLimit);
        }
        if let Some(name) = if_present(entry)?.and_then(|e| e.file_name().into_string().ok()) {
            result.push(name);
        }
    }
    result.sort_unstable();
    Ok(result)
}

fn attribute(path: &Path, max: usize) -> io::Result<Vec<u8>> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOCTTY)
        .open(path)?;
    if !file.metadata()?.is_file() {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut bytes = Vec::new();
    file.take(max as u64 + 1).read_to_end(&mut bytes)?;
    if bytes.len() > max {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(bytes)
}

fn text(path: &Path) -> io::Result<String> {
    String::from_utf8(attribute(path, SYSFS_TEXT_MAX)?)
        .map_err(|_| io::ErrorKind::InvalidData.into())
}

fn usb_ids(parent: &Path, vendor: &str, product: &str) -> io::Result<bool> {
    let actual_vendor = text(&parent.join("idVendor"))?;
    Ok(actual_vendor.trim().eq_ignore_ascii_case(vendor)
        && text(&parent.join("idProduct"))?
            .trim()
            .eq_ignore_ascii_case(product))
}

fn digits(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|c| c.is_ascii_digit())
}

fn topology(value: &str, nonzero: bool) -> Option<(&str, &str)> {
    let (bus, ports) = value.split_once('-')?;
    let valid = |s: &str| digits(s) && (!nonzero || !s.starts_with('0'));
    (valid(bus) && ports.split('.').all(valid)).then_some((bus, ports))
}

pub fn valid_hub(value: &str) -> bool {
    topology(value, true).is_some()
}

// Kernel attributes use ASCII. Accept leading zeroes, a leading plus, and
// the digit separators accepted by int(value, base) in the Python reader.
fn integer(s: &str, radix: u32) -> Option<u32> {
    let s = s.trim();
    let s = s.strip_prefix('+').unwrap_or(s);
    let prefixed = radix == 16 && (s.starts_with("0x") || s.starts_with("0X"));
    let s = if prefixed { &s[2..] } else { s };
    let mut value = 0u32;
    let mut digit_before = prefixed;
    for c in s.chars() {
        if c == '_' {
            if !digit_before {
                return None;
            }
            digit_before = false;
        } else {
            value = value.checked_mul(radix)?.checked_add(c.to_digit(radix)?)?;
            digit_before = true;
        }
    }
    (!s.is_empty() && digit_before).then_some(value)
}

fn is_eye_usb(device: &Path) -> io::Result<bool> {
    let vendor_matches = || -> io::Result<bool> {
        Ok(attribute(&device.join("idVendor"), SYSFS_TEXT_MAX)?
            .trim_ascii()
            .eq_ignore_ascii_case(b"2104"))
    };
    if !vendor_matches()? {
        return Ok(false);
    }
    let raw = match attribute(&device.join("idProduct"), SYSFS_TEXT_MAX) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            if !vendor_matches()? {
                return Err(e);
            }
            return Err(io::ErrorKind::InvalidData.into());
        }
        other => other?,
    };
    let product = raw.trim_ascii();
    if product.len() != 4 || !product.iter().all(u8::is_ascii_hexdigit) {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(product.eq_ignore_ascii_case(b"020f"))
}

fn usb_number(device: &Path, field: &str) -> io::Result<u32> {
    let value = match text(&device.join(field)) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            if !is_eye_usb(device)? {
                return Err(e);
            }
            return Err(io::ErrorKind::InvalidData.into());
        }
        other => other?,
    };
    integer(&value, 10)
        .filter(|n| (1..=999).contains(n))
        .ok_or_else(|| io::ErrorKind::InvalidData.into())
}

pub fn discover_usb(root: &Path) -> Result<Vec<UsbCandidate>, Error> {
    let dir = root.join("bus/usb/devices");
    let mut result = Vec::new();
    for name in entries(&dir)? {
        if topology(&name, false).is_none() {
            continue;
        }
        let path = dir.join(&name);
        if if_present(is_eye_usb(&path))? != Some(true) {
            continue;
        }
        let Some(bus) = if_present(usb_number(&path, "busnum"))? else {
            continue;
        };
        let Some(device) = if_present(usb_number(&path, "devnum"))? else {
            continue;
        };
        result.push(UsbCandidate {
            topology: name.clone(),
            sysfs_name: name,
            device_node: format!("/dev/bus/usb/{bus:03}/{device:03}"),
        });
    }
    Ok(result)
}

pub fn htc_usb_port(device: &Path, require_product: bool) -> io::Result<Option<String>> {
    for parent in device.ancestors() {
        if let Some(name) = parent.file_name().and_then(|n| n.to_str()) {
            if topology(name, false).is_some() {
                // Stop at the nearest USB device even if a higher hub happens
                // to carry the HTC VID/PID.
                if !usb_ids(parent, "0bb4", "0309")? {
                    return Ok(None);
                }
                if require_product
                    && !hid::is_vive_pro_product(&attribute(
                        &parent.join("product"),
                        SYSFS_TEXT_MAX,
                    )?)
                {
                    return Ok(None);
                }
                return Ok(Some(name.to_owned()));
            }
        }
    }
    Ok(None)
}

fn is_htc_hid(device: &Path) -> io::Result<bool> {
    let data = text(&device.join("uevent"))?;
    let Some(id) = data
        .lines()
        .rev()
        .find_map(|line| line.strip_prefix("HID_ID="))
    else {
        return Ok(false);
    };
    Ok(id
        .split(':')
        .map(|part| integer(part, 16))
        .eq([Some(3), Some(0xbb4), Some(0x309)]))
}

/// Unscoped control-node discovery follows hid_control.control_nodes: only
/// the HID uevent identity is required. Topology-bound discovery is stricter.
pub fn discover_control_nodes(dir: &Path) -> Result<Vec<String>, Error> {
    let mut result = Vec::new();
    for name in entries(dir)? {
        if name.starts_with("hidraw")
            && if_present(is_htc_hid(&dir.join(&name).join("device")))? == Some(true)
        {
            result.push(format!("/dev/{name}"));
        }
    }
    Ok(result)
}

pub fn discover_hid(root: &Path, status_only: bool) -> Result<Vec<HidCandidate>, Error> {
    let dir = root.join("class/hidraw");
    let mut result = Vec::new();
    for name in entries(&dir)? {
        if !name.strip_prefix("hidraw").is_some_and(digits) {
            continue;
        }
        let Some(device) = if_present(dir.join(&name).join("device").canonicalize())? else {
            continue;
        };
        let Some(port) = if_present(htc_usb_port(&device, status_only))?.flatten() else {
            continue;
        };
        if if_present(is_htc_hid(&device))? != Some(true) {
            continue;
        }
        if status_only {
            let descriptor = match attribute(&device.join("report_descriptor"), hid::MAX_DESCRIPTOR)
            {
                Err(e) if e.kind() == io::ErrorKind::InvalidData => continue, // Unsupported descriptor.
                result => if_present(result)?,
            };
            let usages = descriptor.and_then(|bytes| hid::top_level_usages(&bytes).ok());
            if !usages.is_some_and(|usages| usages.contains(&(0xff00, 1))) {
                continue;
            }
        }
        result.push(HidCandidate {
            node: format!("/dev/{name}"),
            usb_topology: port,
        });
    }
    Ok(result)
}

fn select<'a>(
    fields: impl Iterator<Item = (&'a str, &'a str)>,
    exact: Option<&str>,
    hub: Option<&str>,
) -> Result<usize, Error> {
    if hub.is_some_and(|value| !valid_hub(value)) {
        return Err(Error::InvalidTopology);
    }
    let mut matching = fields.enumerate().filter(|(_, (name, port))| {
        exact.is_none_or(|s| s == *name)
            && hub.is_none_or(|s| {
                port.strip_prefix(s)
                    .is_some_and(|tail| tail.starts_with('.'))
            })
    });
    let (index, _) = matching.next().ok_or(Error::NotFound)?;
    let extra = matching.count();
    if extra == 0 {
        Ok(index)
    } else {
        Err(Error::Ambiguous(1 + extra))
    }
}

pub fn select_usb(
    items: &[UsbCandidate],
    name: Option<&str>,
    hub: Option<&str>,
) -> Result<usize, Error> {
    select(
        items
            .iter()
            .map(|c| (c.sysfs_name.as_str(), c.topology.as_str())),
        name,
        hub,
    )
}

pub fn select_hid(
    items: &[HidCandidate],
    port: Option<&str>,
    hub: Option<&str>,
) -> Result<usize, Error> {
    select(
        items
            .iter()
            .map(|c| (c.usb_topology.as_str(), c.usb_topology.as_str())),
        port,
        hub,
    )
}

fn normalized(component: &str) -> &str {
    let s = component.trim_start_matches('0');
    if s.is_empty() {
        "0"
    } else {
        s
    }
}

pub fn relationship(eye: &str, hid: &str) -> Result<Option<(String, usize)>, Error> {
    let (bus_a, a) = topology(eye, false).ok_or(Error::InvalidTopology)?;
    let (bus_b, b) = topology(hid, false).ok_or(Error::InvalidTopology)?;
    if normalized(bus_a) != normalized(bus_b) {
        return Ok(None);
    }
    let common: Vec<_> = a
        .split('.')
        .map(normalized)
        .zip(b.split('.').map(normalized))
        .take_while(|(x, y)| x == y)
        .map(|(x, _)| x)
        .collect();
    if common.is_empty() {
        return Ok(None);
    }
    let distance = a.split('.').count() + b.split('.').count() - 2 * common.len();
    Ok(Some((
        format!("{}-{}", normalized(bus_a), common.join(".")),
        distance,
    )))
}

#[cfg(test)]
mod tests;
