//! Linux-only combined data and preview request, negotiated at registration.
use super::{invalid_wire, ClientState, Dispatch, ModuleRegistry, ModuleState, WireError, NO_DATA};
use crate::file_callback_frames::{read_snapshot_body, EyeReadTarget};
use std::io;

pub(super) const OFFER: &[u8] = b"0.1.0-linux;SRSNAP1";
pub(super) const ACK: &[u8] = b"SRSNAP01";
pub(super) const COMMAND: u16 = 0x4c53;

fn reply(sequence: u16, status: i32, data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(6 + data.len());
    out.extend_from_slice(&sequence.to_le_bytes());
    out.extend_from_slice(&status.to_le_bytes());
    out.extend_from_slice(data);
    out
}

fn require_module(
    registry: &ModuleRegistry,
    handle: i32,
    kind: i32,
    owner: u32,
) -> Result<(), i32> {
    let module = registry
        .modules()
        .get(&handle)
        .filter(|m| m.kind == kind)
        .ok_or(1011)?;
    if module.state != ModuleState::Running || !module.owners.contains(&owner) {
        return Err(-1);
    }
    Ok(())
}

impl Dispatch {
    pub(super) fn snapshot(&self, client: &ClientState, packet: &[u8]) -> io::Result<Vec<u8>> {
        if packet.len() != 14 {
            return Err(invalid_wire(WireError::InvalidRequest));
        }
        let word = |n| u16::from_le_bytes([packet[n], packet[n + 1]]);
        let pid = u32::from_le_bytes(packet[..4].try_into().unwrap());
        let sequence = word(4);
        let camera = i32::from(word(8));
        let predictor = word(10);
        let family = word(12);
        let (read_revision, revision) = {
            let state = self.lock();
            let registry = &state.registry;
            if !registry.active() || client.snapshot_epoch != Some(registry.output_epoch()) {
                return Ok(reply(sequence, -2, &[]));
            }
            let (camera_kind, predictor_kind) = match family {
                2 => (11, 14),
                3 => (9, 15),
                _ => return Ok(reply(sequence, 1, &[])),
            };
            if let Err(status) = require_module(registry, camera, camera_kind, pid) {
                return Ok(reply(sequence, status, &[]));
            }
            if predictor != u16::MAX {
                let handle = i32::from(predictor);
                if let Err(status) = require_module(registry, handle, predictor_kind, pid) {
                    return Ok(reply(sequence, status, &[]));
                }
                if !registry.links().contains(&(camera, handle)) {
                    return Ok(reply(sequence, NO_DATA, &[]));
                }
            } else if family == 3 {
                return Ok(reply(sequence, 1011, &[]));
            }
            (registry.read_revision(), registry.revision())
        };
        let target = if family == 2 && predictor != u16::MAX {
            EyeReadTarget::Predictor(self.hosted_read(11), self.hosted_read(14))
        } else {
            EyeReadTarget::Camera(self.hosted_read(11))
        };
        let body = read_snapshot_body(&self.root, family, target, |stamp, mode| {
            predictor == u16::MAX || self.predictor_ready(14, stamp, mode)
        })
        .ok()
        .flatten();
        let Some(body) = body else {
            return Ok(reply(sequence, NO_DATA, &[]));
        };
        {
            let state = self.lock();
            let registry = &state.registry;
            if registry.read_revision() != read_revision {
                return Ok(reply(sequence, NO_DATA, &[]));
            }
            // A second connection for this PID can release its share while a
            // different owner keeps the module running and its read revision stable.
            if registry.revision() != revision {
                for handle in [
                    Some(camera),
                    (predictor != u16::MAX).then_some(i32::from(predictor)),
                ]
                .into_iter()
                .flatten()
                {
                    if !registry
                        .modules()
                        .get(&handle)
                        .is_some_and(|m| m.owners.contains(&pid))
                    {
                        return Ok(reply(sequence, NO_DATA, &[]));
                    }
                }
            }
        }
        Ok(reply(sequence, 0, &body))
    }
}

#[cfg(test)]
mod tests;
