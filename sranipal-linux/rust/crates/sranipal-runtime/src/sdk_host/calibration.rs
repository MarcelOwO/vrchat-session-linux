//! Bridge the ViveSR camera properties to the eye producer's calibration mailbox.
#[cfg(test)]
mod tests;

use crate::{
    local_endpoint::client::{connect, transfer},
    master_wire::{ControlOperation, ControlReply},
};
use std::{
    fs::File,
    io::{self, Read},
    path::Path,
    time::{Duration, Instant},
};

const NO_DATA: i32 = 13;
const UNAVAILABLE: i32 = 1025;

#[derive(Clone, Copy)]
struct Reply {
    status: i32,
    handle_or_request: i32,
    htc: i32,
    outcome: i32,
}

enum Failure {
    BeforeSend(i32),
    LostReply,
}

fn exchange(
    root: &Path,
    operation: u32,
    handle: i32,
    command: i32,
    point: [f32; 3],
) -> Result<Reply, Failure> {
    let deadline = Instant::now() + Duration::from_millis(500);
    let socket = connect(root, "eye-calibration.sock", deadline).map_err(|e| {
        Failure::BeforeSend(match e.kind() {
            io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused => UNAVAILABLE,
            _ => NO_DATA,
        })
    })?;
    let mut request = [0u8; 32];
    request[..8].copy_from_slice(b"SRCALIB1");
    request[8..12].copy_from_slice(&operation.to_le_bytes());
    request[12..16].copy_from_slice(&handle.to_le_bytes());
    request[16..20].copy_from_slice(&command.to_le_bytes());
    for (field, value) in request[20..].as_chunks_mut::<4>().0.iter_mut().zip(point) {
        field.copy_from_slice(&value.to_le_bytes());
    }
    let bytes = transfer::<20>(socket, &request, deadline).map_err(|_| Failure::LostReply)?;
    let word = |offset| i32::from_le_bytes(bytes[offset..offset + 4].try_into().unwrap());
    Ok(Reply {
        status: word(0),
        handle_or_request: word(4),
        htc: word(12),
        outcome: word(16),
    })
}

fn status(reply: Result<Reply, Failure>) -> Result<Reply, i32> {
    match reply {
        Ok(r) if r.status == 0 => Ok(r),
        Ok(r) if matches!(r.status, -2 | 1 | 13 | 1017 | 1025) => Err(r.status),
        Err(Failure::BeforeSend(code)) => Err(code),
        _ => Err(NO_DATA),
    }
}

fn acquire(root: &Path) -> Result<i32, i32> {
    // The producer retains the allocation token until release. Looking up that
    // token after a lost response cannot accidentally create a second handle.
    let mut token = [0; 8];
    let mut random = File::open("/dev/urandom").map_err(|_| NO_DATA)?;
    while token == [0; 8] {
        random.read_exact(&mut token).map_err(|_| NO_DATA)?;
    }
    let a = i32::from_le_bytes(token[..4].try_into().unwrap());
    let b = i32::from_le_bytes(token[4..].try_into().unwrap());
    let first = exchange(root, 1, a, b, [0.; 3]);
    let r = match first {
        Err(Failure::LostReply)
        | Ok(Reply {
            status: 0,
            handle_or_request: ..=0,
            ..
        }) => status(exchange(root, 12, a, b, [0.; 3])).map_err(|_| NO_DATA)?,
        other => status(other)?,
    };
    if r.handle_or_request > 0 {
        Ok(r.handle_or_request)
    } else {
        Err(NO_DATA)
    }
}

pub(super) fn forward(
    root: &Path,
    parameter: i16,
    request: ControlOperation,
) -> (i32, ControlReply) {
    use ControlReply::{Empty, Handle};
    match request {
        ControlOperation::GetCalibration => match acquire(root) {
            Ok(handle) => (0, Handle(handle)),
            Err(code) => (code, Handle(0)),
        },
        ControlOperation::SetCalibration { handle, point } => {
            let (operation, command) = match parameter {
                5 => (2, 0), // release
                6 => (5, 0), // consume the command result
                7..=12 => (3, i32::from(parameter)),
                _ => return (1, Empty),
            };
            let result = status(exchange(
                root,
                operation,
                handle,
                command,
                point.unwrap_or_default(),
            ));
            let code = match result {
                Err(code) => code,
                Ok(r) if parameter == 6 => {
                    if r.outcome == 1 && r.htc != i32::MIN {
                        r.htc
                    } else {
                        319
                    }
                }
                Ok(_) => 0,
            };
            (code, Empty)
        }
        _ => (1, Empty),
    }
}
