//! Eye service clock scheduling. Time, transfer outcomes and request ownership
//! come from the caller. All scheduling timestamps are in monotonic seconds;
//! estimator sample timestamps and measurement ages use integer microseconds.

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Error {
    InvalidTime,
    InvalidInterval,
    InvalidAttempts,
    InvalidToken,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Request {
    pub token: u64,
    /// Exchanges already attempted for this caller.
    pub attempts: u32,
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Schedule {
    pub next_sync: Option<f64>,
    pub pending: Option<Request>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u32)]
pub enum Outcome {
    Accepted = 0,
    /// Exchange completed, but the estimator rejected the round-trip delay.
    Slow = 1,
    /// An attempted exchange returned no new clock sample.
    NoSample = 2,
    /// The deadline expired before submission; the periodic deadline survives.
    NotSubmitted = 3,
}

impl Outcome {
    pub fn rejected(self) -> bool {
        matches!(self, Self::Slow | Self::NoSample)
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Completion {
    pub token: u64,
    /// SDK status: success (0), attempts exhausted (-1), unavailable (13).
    pub status: i32,
}

fn positive_duration(value: f64) -> Result<(), Error> {
    if value.is_finite() && value > 0.0 {
        Ok(())
    } else {
        Err(Error::InvalidInterval)
    }
}

impl Schedule {
    fn validate(&self) -> Result<(), Error> {
        if self.next_sync.is_some_and(f64::is_nan) {
            return Err(Error::InvalidTime);
        }
        if let Some(request) = self.pending {
            if request.token == 0 {
                return Err(Error::InvalidToken);
            }
            // The 999th attempt always completes or exhausts the request.
            if request.attempts >= 999 {
                return Err(Error::InvalidAttempts);
            }
        }
        Ok(())
    }

    /// Pick a periodic or requested exchange. `waiting` describes the newly
    /// dequeued token, or the existing pending token if no new one arrived.
    pub fn begin(
        &mut self,
        now: f64,
        new_token: Option<u64>,
        waiting: bool,
    ) -> Result<bool, Error> {
        self.validate()?;
        if !now.is_finite() {
            return Err(Error::InvalidTime);
        }
        if new_token == Some(0) {
            return Err(Error::InvalidToken);
        }
        if let Some(token) = new_token {
            self.pending = Some(Request { token, attempts: 0 });
        }
        if !waiting {
            self.pending = None;
        }
        Ok(self.pending.is_some() || self.next_sync.is_none_or(|due| now >= due))
    }

    /// Finish one exchange. Retryable failures retain the caller's token, so
    /// the next scheduling turn can retry ahead of the periodic deadline.
    /// Ambiguous legacy transfers and fatal I/O errors belong to the transport
    /// failure path; they must never be reported here as `NotSubmitted`.
    pub fn finish(
        &mut self,
        outcome: Outcome,
        now: f64,
        interval: f64,
        limit: u32,
    ) -> Result<Option<Completion>, Error> {
        self.validate()?;
        if !now.is_finite() {
            return Err(Error::InvalidTime);
        }
        positive_duration(interval)?;
        if !(1..=999).contains(&limit) {
            return Err(Error::InvalidAttempts);
        }

        if outcome != Outcome::NotSubmitted {
            self.next_sync = Some(now + interval);
        }
        let Some(request) = self.pending.as_mut() else {
            return Ok(None);
        };
        let status = match outcome {
            Outcome::Accepted | Outcome::Slow => 0,
            Outcome::NotSubmitted => 13,
            Outcome::NoSample => {
                request.attempts += 1;
                if request.attempts < limit {
                    return Ok(None);
                }
                -1
            }
        };
        let token = request.token;
        self.pending = None;
        Ok(Some(Completion { token, status }))
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u32)]
pub enum Gate {
    Allow = 0,
    Unsynchronized = 1,
    Stale = 2,
}

/// Admit a wearable event using the sample that supplied its offset. Images
/// and foveated callbacks are independent of this clock gate.
pub fn gate(
    has_offset: bool,
    selected_after_us: Option<u64>,
    now_us: u64,
    max_age: Option<f64>,
) -> Result<Gate, Error> {
    if let Some(age) = max_age {
        positive_duration(age)?;
    }
    if !has_offset {
        return Ok(Gate::Unsynchronized);
    }
    let Some(max_age) = max_age else {
        return Ok(Gate::Allow);
    };
    let age = selected_after_us.and_then(|then| now_us.checked_sub(then));
    // Python compares an integer delta to this binary64 product exactly.
    // Truncating the positive bound before comparing preserves one-us edges
    // even above 2^53. Saturation also covers a very large age limit.
    let limit_us = (max_age * 1_000_000.) as u64;
    Ok(if age.is_some_and(|us| us <= limit_us) {
        Gate::Allow
    } else {
        Gate::Stale
    })
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u32)]
pub enum PumpAction {
    Wait = 0,
    Sync = 1,
    Poll = 2,
}

/// Service turns that spend their entire budget on a clock exchange leave
/// `poll_due` set. The next turn services bulk input first.
pub fn pump_action(
    streaming: bool,
    poll_due: bool,
    now: f64,
    deadline: f64,
) -> Result<PumpAction, Error> {
    if !now.is_finite() || deadline.is_nan() {
        return Err(Error::InvalidTime);
    }
    Ok(if now >= deadline {
        PumpAction::Wait
    } else if streaming && !poll_due {
        PumpAction::Sync
    } else {
        PumpAction::Poll
    })
}

#[cfg(test)]
mod tests;
