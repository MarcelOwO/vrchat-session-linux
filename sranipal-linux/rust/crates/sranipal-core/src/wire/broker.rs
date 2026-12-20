//! Host request policy, separate from the original on-wire protocol.
//! Explicit cancellation/expiry retires local tracking only; no implicit resend.
use std::{collections::BTreeMap, num::NonZeroU32};
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Pending {
    pub identity: u32,
    pub opcode: u32,
    pub generation: u64,
    pub deadline: f64,
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    InvalidTime,
    Capacity,
    Exhausted,
    Identity,
    Generation,
}
#[derive(Debug, Clone, PartialEq)]
pub enum Acceptance {
    Accepted(Pending),
    Expired(Pending),
    Unrelated,
}
pub struct Broker {
    maximum: usize,
    next: u64,
    generation: u64,
    pending: BTreeMap<u32, Pending>,
}
impl Broker {
    pub fn new(maximum: usize) -> Result<Self, Error> {
        Self::starting_at(maximum, NonZeroU32::MIN)
    }

    /// Start an empty broker at a known request ID for an established-session
    /// replay. Live operation carries the same broker through the session.
    pub fn starting_at(maximum: usize, first: NonZeroU32) -> Result<Self, Error> {
        if !(1..=4096).contains(&maximum) {
            return Err(Error::Capacity);
        }
        Ok(Self {
            maximum,
            next: first.get().into(),
            generation: 0,
            pending: BTreeMap::new(),
        })
    }
    pub fn info(&self) -> (u64, u64, usize) {
        (self.generation, self.next, self.pending.len())
    }
    pub fn next_identity(&self) -> Result<u32, Error> {
        if self.pending.len() >= self.maximum {
            return Err(Error::Capacity);
        }
        u32::try_from(self.next).map_err(|_| Error::Exhausted)
    }
    pub fn commit(
        &mut self,
        identity: u32,
        opcode: u32,
        now: f64,
        timeout: f64,
    ) -> Result<Pending, Error> {
        if identity != self.next_identity()? {
            return Err(Error::Identity);
        }
        let deadline = now + timeout;
        if !now.is_finite() || !timeout.is_finite() || timeout <= 0.0 || !deadline.is_finite() {
            return Err(Error::InvalidTime);
        }
        let pending = Pending {
            identity,
            opcode,
            generation: self.generation,
            deadline,
        };
        self.pending.insert(identity, pending);
        self.next += 1;
        Ok(pending)
    }
    pub fn matching(&self, identity: u32, opcode: u32) -> Option<Pending> {
        self.pending
            .get(&identity)
            .filter(|p| p.opcode == opcode)
            .copied()
    }
    pub fn accept(&mut self, identity: u32, opcode: u32, now: f64) -> Result<Acceptance, Error> {
        if !now.is_finite() {
            return Err(Error::InvalidTime);
        }
        let Some(&p) = self.pending.get(&identity) else {
            return Ok(Acceptance::Unrelated);
        };
        if p.opcode != opcode {
            return Ok(Acceptance::Unrelated);
        }
        self.pending.remove(&identity);
        Ok(if now >= p.deadline {
            Acceptance::Expired(p)
        } else {
            Acceptance::Accepted(p)
        })
    }
    pub fn expire(&mut self, now: f64) -> Result<Vec<Pending>, Error> {
        if !now.is_finite() {
            return Err(Error::InvalidTime);
        }
        let expired = self
            .pending
            .values()
            .filter(|p| now >= p.deadline)
            .copied()
            .collect::<Vec<_>>();
        for p in &expired {
            self.pending.remove(&p.identity);
        }
        Ok(expired)
    }
    pub fn cancel(&mut self, identity: u32) -> Option<Pending> {
        self.pending.remove(&identity)
    }
    pub fn disconnect(&mut self) -> Result<Vec<Pending>, Error> {
        let generation = self.generation.checked_add(1).ok_or(Error::Generation)?;
        let retired = self.pending.values().copied().collect();
        self.pending.clear();
        self.generation = generation;
        Ok(retired)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn correlation_deadline_and_generation() {
        let mut b = Broker::new(2).unwrap();
        b.commit(1, 1010, 0., 1.).unwrap();
        b.commit(2, 1020, 0., 1.).unwrap();
        assert_eq!(b.next_identity(), Err(Error::Capacity));
        assert_eq!(b.accept(1, 1020, 0.).unwrap(), Acceptance::Unrelated);
        assert!(matches!(
            b.accept(2, 1020, 0.999).unwrap(),
            Acceptance::Accepted(_)
        ));
        assert!(matches!(
            b.accept(1, 1010, 1.).unwrap(),
            Acceptance::Expired(_)
        ));
        b.commit(3, 1, 2., 1.).unwrap();
        let retired = b.disconnect().unwrap();
        assert_eq!(retired.len(), 1);
        assert_eq!(b.next_identity().unwrap(), 4);
        assert_eq!(b.info().0, 1);
        assert_eq!(b.accept(3, 1, 2.).unwrap(), Acceptance::Unrelated);
    }
    #[test]
    fn exhaustion_invalid_time_and_builder_failure_do_not_consume_identity() {
        let mut b = Broker::new(2).unwrap();
        assert_eq!(b.commit(2, 1, 0., 1.), Err(Error::Identity));
        assert_eq!(b.next_identity().unwrap(), 1);
        assert_eq!(b.commit(1, 1, f64::NAN, 1.), Err(Error::InvalidTime));
        assert_eq!(b.next_identity().unwrap(), 1);
        b.commit(1, 1, 0., 1.).unwrap();
        assert_eq!(b.expire(f64::NAN), Err(Error::InvalidTime));
        assert_eq!(b.info().2, 1);
        let mut b = Broker::starting_at(2, NonZeroU32::MAX).unwrap();
        b.commit(u32::MAX, 1, 0., 1.).unwrap();
        b.cancel(u32::MAX);
        assert_eq!(b.next_identity(), Err(Error::Exhausted));
    }
}
