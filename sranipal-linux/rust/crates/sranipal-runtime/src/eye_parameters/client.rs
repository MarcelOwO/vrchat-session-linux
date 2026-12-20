//! One bounded, synchronous request to the producer that owns the socket.
use super::{ParameterResult, Request, INVALID, NAME, NO_DATA, TIMEOUT};
use crate::local_endpoint::client::{connect, transfer};
use std::{io, path::Path, time::Instant};

pub fn exchange(root: &Path, request: Request) -> ParameterResult {
    exchange_until(root, request, Instant::now() + TIMEOUT)
}

pub(crate) fn exchange_until(root: &Path, request: Request, deadline: Instant) -> ParameterResult {
    let socket = connect(root, NAME, deadline).map_err(|error| {
        if matches!(
            request,
            Request::CalibrationNeeded
                | Request::Predictor(..)
                | Request::Hosted(..)
                | Request::HostedCamera(..)
                | Request::HostedCameraGet
                | Request::HostedCameraSet(..)
                | Request::RestoreHostedCamera { .. }
        ) && matches!(
            error.kind(),
            io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
        ) {
            1023
        } else {
            NO_DATA
        }
    })?;
    let reply = transfer::<12>(socket, &request.encode(), deadline).map_err(|_| NO_DATA)?;
    let status = i32::from_le_bytes(reply[..4].try_into().unwrap());
    let value = f64::from_le_bytes(reply[4..].try_into().unwrap());
    match status {
        0 if request.valid_result(value) => Ok(value),
        INVALID => Err(INVALID),
        _ => Err(NO_DATA),
    }
}

/// An absent producer is distinct from a connected producer lacking a fresh measurement.
pub fn get_calibration_needed(root: &Path) -> Result<bool, i32> {
    exchange(root, Request::CalibrationNeeded).map(|value| value == 1.0)
}
