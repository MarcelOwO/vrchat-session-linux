//! Serve a file-backed SDK reader with its own latest-publication cursor.
use super::{handshake, poll, send_segments, Delivery, PUB};
use crate::file_callback_frames::FileCallbackCursor;
use std::{
    io::{self, IoSlice},
    os::fd::BorrowedFd,
    time::Duration,
};

const FILE_POLL: Duration = Duration::from_millis(8);

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct FileCallbackState {
    /// False when this subscriber's registered module identity is retired.
    pub alive: bool,
    /// A temporarily stopped producer can resume on this same connection.
    pub running: bool,
    /// Changes when the producer or its output lifetime changes.
    pub generation: u64,
}

impl FileCallbackState {
    fn cancellation(self, expected_generation: u64) -> Option<Delivery> {
        if !self.alive {
            Some(Delivery::Closed)
        } else if !self.running || self.generation != expected_generation {
            Some(Delivery::Obsolete)
        } else {
            None
        }
    }
}

/// Serve one borrowed, connected SDK stream. The owner closes it on return.
/// `state` must return a coherent view of this subscriber and its producer.
pub fn serve_file_callback(
    fd: BorrowedFd<'_>,
    cursor: &mut FileCallbackCursor,
    mut state: impl FnMut() -> FileCallbackState,
) -> io::Result<()> {
    if !handshake(fd, || state().alive)? {
        return Ok(());
    }
    if send_segments(fd, &mut [IoSlice::new(&PUB)], || {
        (!state().alive).then_some(Delivery::Closed)
    })? != Delivery::Complete
    {
        return Ok(());
    }

    let mut seen_generation = None;
    while poll(fd, libc::POLLIN, FILE_POLL)? == 0 {
        let before = state();
        if !before.alive {
            break;
        }
        if !before.running {
            continue;
        }
        if seen_generation != Some(before.generation) {
            cursor.reset();
            seen_generation = Some(before.generation);
        }

        let payload = match cursor.prepare() {
            Ok(payload) => payload,
            Err(_) => {
                // A missing, damaged or concurrently replaced publication does
                // not end the subscriber. The next poll can observe its repair.
                cursor.rollback();
                continue;
            }
        };
        let delivery = match payload {
            Some(bytes) => {
                let length = (bytes.len() as u64).to_be_bytes();
                send_segments(
                    fd,
                    &mut [IoSlice::new(&length), IoSlice::new(bytes)],
                    || state().cancellation(before.generation),
                )
            }
            None => Ok(state()
                .cancellation(before.generation)
                .unwrap_or(Delivery::Complete)),
        };
        match delivery {
            Ok(Delivery::Complete) => cursor.accept(),
            Ok(Delivery::Obsolete) => cursor.rollback(),
            Ok(Delivery::Closed) => {
                cursor.rollback();
                break;
            }
            Err(error) => {
                cursor.rollback();
                return Err(error);
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests;
